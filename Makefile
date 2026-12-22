.PHONY: help backend-install backend-run backend-test frontend-install frontend-run frontend-build docker-config docker-up docker-down

help:
	@echo "Available targets:"
	@echo "  backend-install   Install backend Python dependencies"
	@echo "  backend-run       Start FastAPI dev server with reload"
	@echo "  backend-test      Run backend pytest suite"
	@echo "  frontend-install  Install frontend npm dependencies"
	@echo "  frontend-run      Start Vite dev server"
	@echo "  frontend-build    Build frontend for production"
	@echo "  docker-config     Validate docker-compose.yml"
	@echo "  docker-up         Start all services with Docker Compose"
	@echo "  docker-down       Stop Docker Compose services"

backend-install:
	cd backend && pip install -r requirements.txt

backend-run:
	cd backend && uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

backend-test:
	cd backend && pytest -v

frontend-install:
	cd frontend && npm install

frontend-run:
	cd frontend && npm run dev

frontend-build:
	cd frontend && npm run build

docker-config:
	docker compose config --quiet

docker-up:
	docker compose up --build

docker-down:
	docker compose down
