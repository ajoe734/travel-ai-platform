.PHONY: test

test:
	python3 -m pytest tests tools/development-orchestrator/test_github_bus.py --ignore=tests/db -v -p scripts.ci_select_tests
	node tests/workbench_frontend_test.cjs
