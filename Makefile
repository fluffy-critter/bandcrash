all: setup format typing pylint doc-requirements

.PHONY: setup
setup:
# 	@echo $$PATH | grep -q homebrew \
# 		&& echo "Homebrew detected on path" 1>&2 \
# 		&& exit 1 || exit 0
	@echo "Current version: $(shell ./get-version.sh)"
	poetry install -E gui

.PHONY: format
format:
	poetry run isort .
	poetry run autopep8 -r --in-place .

.PHONY: test
test: setup
	# this really should be done using pytest but ugh
	rm -rf test_output
	mkdir -p test_output/album/mp3/dir_should_be_removed
	mkdir -p test_output/album/mp3/extraneous-dir
	touch test_output/album/mp3/extraneous-file.txt
	touch test_output/album/mp3/dir_should_be_removed/extraneous-file.txt
	poetry run bandcrash -vvv tests/album test_output/album --cdda
	poetry run bandcrash tests/album/test-options.json test_output/test-options --no-butler
	poetry run bandcrash -vvv --init tests/derived test_output/derived --json derived.json
	poetry run bandcrash -vvv tests/multidisc-start.bcalbum test_output/multidisc-start --cdda
	poetry run bandcrash -vvv tests/multidisc.bcalbum test_output/multidisc --cdda
	poetry run bandcrash -vvv tests/sections.bcalbum test_output/sections --cdda
	# make sure extraneous files got cleaned up
	find test_output -name '*extraneous*' | grep . ; [ $$? -ne 0 ]

.PHONY: pylint
pylint:
	poetry run pylint bandcrash --extension-pkg-allow-list=PySide6

.PHONY: typing
typing:
	poetry run mypy -p bandcrash --ignore-missing-imports --check-untyped-defs

.PHONY: preflight
preflight:
	@echo "Checking commit status..."
	@git status --porcelain | grep -q . \
		&& echo "You have uncommitted changes" 1>&2 \
		&& exit 1 || exit 0
	@echo "Checking branch..."
	@[ "$(shell git rev-parse --abbrev-ref HEAD)" != "main" ] \
		&& echo "Can only build from main" 1>&2 \
		&& exit 1 || exit 0
	@echo "Checking upstream..."
	@git fetch \
		&& [ "$(shell git rev-parse main)" != "$(shell git rev-parse main@{upstream})" ] \
		&& echo "main branch differs from upstream" 1>&2 \
		&& exit 1 || exit 0

.PHONY: build
build: setup preflight pylint typing
	poetry build

.PHONY: clean
clean:
	rm -rf dist .mypy_cache .pytest_cache .coverage
	find . -name __pycache__ -print0 | xargs -0 rm -r

.PHONY: upload
upload: clean test build doc
	poetry publish

.PHONY: doc-requirements
doc-requirements: docs/requirements.txt
docs/requirements.txt: setup poetry.lock
	poetry export -o docs/requirements.txt --all-extras --with=dev

.PHONY: doc
doc: doc-requirements
	poetry run sphinx-build -b html docs/ docs/_build -D html_theme=alabaster

.PHONY: app
app: setup format pylint typing doc-requirements
	poetry run pyinstaller Bandcrash.spec -y --clean

.PHONY: upload-mac
upload-mac: doc app preflight
	rm -rf dist/macos
	mkdir -p dist/macos
	cp -a dist/Bandcrash.app dist/macos
	cp -a docs/_build dist/macos/docs
	butler push dist/macos fluffy/bandcrash:macos-$(shell uname -m) \
		--userversion=$(shell ./get-version.sh) \
		--fix-permissions

.PHONY: upload-win
upload-win: doc app preflight
	rm -rf dist/win
	mkdir -p dist/win
	cp dist/bandcrash-gui.exe dist/win/Bandcrash.exe
	cp -a docs/_build dist/win/docs
	butler push dist/win fluffy/bandcrash:win \
		--userversion=$(shell ./get-version.sh) \
		--fix-permissions

.PHONY: upload-linux
upload-linux: doc app preflight
	rm -rf dist/linux
	mkdir -p dist/linux
	cp dist/bandcrash-gui dist/linux/bandcrash
	cp -a docs/_build dist/linux/docs
	butler push dist/linux fluffy/bandcrash:linux \
		--userversion=$(shell ./get-version.sh) \
		--fix-permissions
