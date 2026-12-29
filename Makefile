.PHONY: test

test:
	python3 -m pytest tests tools/development-orchestrator/test_github_bus.py --ignore=tests/db -v
	node tests/workbench_frontend_test.cjs
