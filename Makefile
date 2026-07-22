.PHONY: help up down logs test api-dev web-dev check-webdav mount unmount openlist-config

help:
	@echo "StreamWeave targets:"
	@echo "  make up              - docker compose up -d --build"
	@echo "  make down            - docker compose down"
	@echo "  make logs            - follow api logs"
	@echo "  make test            - run pytest"
	@echo "  make api-dev         - run API locally (needs postgres/redis or sqlite tests)"
	@echo "  make openlist-config - configure OpenList local /Media storage"
	@echo "  make mount           - host rclone mount WebDAV"
	@echo "  make unmount         - unmount WebDAV"
	@echo "  make check-webdav    - health check library + webdav + mount"

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f streamweave-api

test:
	python -m pytest -q

api-dev:
	PYTHONPATH=. uvicorn apps.api.main:app --reload --host 0.0.0.0 --port 8080

web-dev:
	cd apps/web && npm install && npm run dev

openlist-config:
	bash scripts/configure-openlist.sh

mount:
	bash scripts/mount-webdav.sh

unmount:
	bash scripts/unmount-webdav.sh

check-webdav:
	bash scripts/check-webdav.sh
