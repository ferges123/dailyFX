.PHONY: backend-install backend-test backend-lint backend-format agent deploy deploy-check

backend-install:
	cd backend && if [ -d ".venv" ]; then .venv/bin/pip install -e ".[test,lint]"; else python3 -m pip install -e ".[test,lint]"; fi

backend-test:
	cd backend && if [ -d ".venv" ]; then .venv/bin/pytest; else python3 -m pytest; fi

backend-lint:
	cd backend && if [ -d ".venv" ]; then .venv/bin/ruff check .; else python3 -m ruff check .; fi

backend-format:
	cd backend && if [ -d ".venv" ]; then .venv/bin/ruff format .; else python3 -m ruff format .; fi

agent:
	./dailyfx-agent --schedule-id $(SCHEDULE_ID) --target $(TARGET)

# Guarded redeploy: refuses to restart the stack while a host CLI or queued run is in flight.
# Extra flags: make deploy ARGS="--no-build"
deploy:
	./scripts/deploy.sh $(ARGS)

deploy-check:
	./scripts/deploy.sh --preflight-only
