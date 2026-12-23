# https://github.com/casey/just
test:
    uv run --no-project --with pytest --with psutil==7.2.2 python -m pytest -q -p no:cacheprovider tests

check:
    uv run --no-project --with ruff ruff check recovery.py tests
    uv run --no-project --with psutil==7.2.2 --with mypy --with types-psutil mypy recovery.py
    uv run --no-project recovery.py --help
