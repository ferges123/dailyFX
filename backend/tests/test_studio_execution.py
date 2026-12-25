import asyncio
import io
import threading
import time

import pytest

# Initialize the test DB first before importing any app modules
from _contract_helpers import configure_contract_test_db
from PIL import Image

test_db = configure_contract_test_db("studio_execution")

from app.services.studio.execution import CPU_BOUND_PREVIEW_SLOT_COUNT, run_module
from app.services.studio.validation import (
    MAX_STUDIO_IMAGE_PIXELS,
    MAX_STUDIO_UPLOAD_BYTES,
    STUDIO_UPLOAD_READ_CHUNK_BYTES,
    StudioUploadValidationError,
    read_studio_upload,
    validate_studio_image_upload,
)


def jpeg_bytes(width: int = 80, height: int = 60, mode: str = "RGB") -> bytes:
    image = Image.new(mode, (width, height), color=120 if mode == "L" else (30, 90, 150))
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


class FakeAssetClient:
    def __init__(self, calls: dict) -> None:
        self.calls = calls

    async def get_asset_data(self, asset_id: str) -> bytes:
        self.calls["client_loop"] = asyncio.get_running_loop()
        return b"source-bytes"

    def sync_helper(self) -> str:
        return "sync"


class RecordingModule:
    label = "Recording"
    default_weight = 1
    source_asset_count = 1
    default_config: dict = {}
    config_schema: list = []

    def __init__(self, name: str, calls: dict, *, block: float = 0.0) -> None:
        self.name = name
        self.calls = calls
        self.block = block

    async def run(self, page_items, config, client, settings):
        self.calls.setdefault("module_loops", []).append(asyncio.get_running_loop())
        self.calls["data"] = await client.get_asset_data("asset-1")
        self.calls["sync"] = client.sync_helper()
        if self.block:
            time.sleep(self.block)
        return "rendered"


def test_cpu_bound_module_runs_off_the_event_loop() -> None:
    calls: dict = {}

    async def scenario() -> None:
        calls["main_loop"] = asyncio.get_running_loop()
        assert (
            await run_module(RecordingModule("pencil_sketch", calls), [], {}, FakeAssetClient(calls), None)
            == "rendered"
        )

    asyncio.run(scenario())

    assert calls["data"] == b"source-bytes"
    assert calls["sync"] == "sync"
    assert calls["module_loops"][0] is not calls["main_loop"]


def test_asset_client_calls_return_to_the_caller_loop() -> None:
    calls: dict = {}

    async def scenario() -> None:
        calls["main_loop"] = asyncio.get_running_loop()
        await run_module(RecordingModule("cartoon", calls), [], {}, FakeAssetClient(calls), None)

    asyncio.run(scenario())

    # httpx pools connections per loop, so the module's awaits have to be served by the loop
    # that owns the client.
    assert calls["client_loop"] is calls["main_loop"]


def test_io_bound_ai_module_stays_on_the_event_loop() -> None:
    calls: dict = {}

    async def scenario() -> None:
        calls["main_loop"] = asyncio.get_running_loop()
        await run_module(RecordingModule("ai_neon_bloom", calls), [], {}, FakeAssetClient(calls), None)

    asyncio.run(scenario())

    assert calls["module_loops"][0] is calls["main_loop"]


def test_cpu_bound_previews_are_bounded_by_slots() -> None:
    active = 0
    peak = 0
    lock = threading.Lock()

    class SlowModule(RecordingModule):
        async def run(self, page_items, config, client, settings):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return "rendered"

    async def scenario() -> None:
        client = FakeAssetClient({})
        await asyncio.gather(*(run_module(SlowModule("hdr", {}), [], {}, client, None) for _ in range(8)))

    asyncio.run(scenario())

    assert peak == CPU_BOUND_PREVIEW_SLOT_COUNT
    assert peak < 8


class FakeUpload:
    def __init__(self, payload: bytes, *, declared_size: int | None = None, chunk: int = 64) -> None:
        self.payload = payload
        self.size = declared_size
        self.chunk = chunk
        self.position = 0
        self.reads = 0

    async def read(self, size: int = -1) -> bytes:
        self.reads += 1
        limit = self.chunk if size in (-1, None) else size
        chunk = self.payload[self.position : self.position + limit]
        self.position += len(chunk)
        return chunk


def test_read_studio_upload_rejects_declared_size_without_reading() -> None:
    upload = FakeUpload(b"", declared_size=MAX_STUDIO_UPLOAD_BYTES + 1)

    with pytest.raises(StudioUploadValidationError, match="25 MB"):
        asyncio.run(read_studio_upload(upload))

    assert upload.reads == 0


def test_read_studio_upload_stops_at_the_cap() -> None:
    payload = b"x" * (MAX_STUDIO_UPLOAD_BYTES + 5 * 1024 * 1024)
    upload = FakeUpload(payload)

    with pytest.raises(StudioUploadValidationError, match="25 MB"):
        asyncio.run(read_studio_upload(upload))

    # The oversized tail must never be buffered.
    assert upload.position < len(payload)
    assert upload.position <= MAX_STUDIO_UPLOAD_BYTES + STUDIO_UPLOAD_READ_CHUNK_BYTES


def test_read_studio_upload_returns_full_content() -> None:
    payload = jpeg_bytes()
    upload = FakeUpload(payload, declared_size=len(payload))

    assert asyncio.run(read_studio_upload(upload)) == payload


def test_studio_image_pixel_cap_stays_at_50_megapixels() -> None:
    assert MAX_STUDIO_IMAGE_PIXELS == 50_000_000


def test_validate_studio_image_upload_rejects_oversized_image() -> None:
    content = jpeg_bytes(7300, 7200, mode="L")

    with pytest.raises(StudioUploadValidationError, match="50 megapixels"):
        validate_studio_image_upload(filename="huge.jpg", content_type="image/jpeg", content=content)


def test_validate_studio_image_upload_accepts_images_under_the_cap() -> None:
    content = jpeg_bytes(7000, 7100, mode="L")

    validated = validate_studio_image_upload(filename="large.jpg", content_type="image/jpeg", content=content)

    assert validated.width * validated.height == 7000 * 7100
    assert validated.width * validated.height <= MAX_STUDIO_IMAGE_PIXELS
