.DEFAULT_GOAL := help

APP_ID := video_merger
# Ustaw na swój login GitHub (musi się zgadzać z <image> w appinfo/info.xml)
GH_USER ?= CHANGE_ME
IMAGE := ghcr.io/$(GH_USER)/$(APP_ID)
# Kontener Nextclouda i nazwa deploy daemona (sprawdź: occ app_api:daemon:list)
NC_CONTAINER ?= nextcloud
DAEMON ?= harp_proxy_docker

.PHONY: help
help:
	@echo "make build        - zbuduj obraz lokalnie"
	@echo "make push         - zbuduj i wypchnij obraz do ghcr.io ($(IMAGE))"
	@echo "make register     - zarejestruj ExApp w Nextcloudzie (docker exec do $(NC_CONTAINER))"
	@echo "make unregister   - wyrejestruj ExApp"
	@echo "Zmienne: GH_USER=$(GH_USER) NC_CONTAINER=$(NC_CONTAINER) DAEMON=$(DAEMON)"

.PHONY: build
build:
	docker build -t $(IMAGE):latest .

.PHONY: push
push:
	# wcześniej: echo $$GITHUB_TOKEN | docker login ghcr.io -u $(GH_USER) --password-stdin
	docker buildx build --push --platform linux/amd64 --tag $(IMAGE):latest .

.PHONY: register
register:
	docker cp appinfo/info.xml $(NC_CONTAINER):/tmp/video_merger_info.xml
	docker exec -u www-data $(NC_CONTAINER) php occ app_api:app:unregister $(APP_ID) --silent --force || true
	docker exec -u www-data $(NC_CONTAINER) php occ app_api:app:register $(APP_ID) $(DAEMON) \
		--info-xml /tmp/video_merger_info.xml --wait-finish

.PHONY: unregister
unregister:
	docker exec -u www-data $(NC_CONTAINER) php occ app_api:app:unregister $(APP_ID) --force
