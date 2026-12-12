build-frontend:
	./frontend/bin/build.sh

deploy-backend:
	./bin/deploy-backend.sh

deploy-frontend:
	./frontend/bin/deploy.sh

.PHONY: destroy destroy-apply
destroy:
	@set -f; ./bin/destroy.py -- $$TARGETS

destroy-apply:
	@set -f; ./bin/destroy.py --apply "$$ACCOUNT_ID" -- $$TARGETS
