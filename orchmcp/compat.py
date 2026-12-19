"""Python 3.9 and 3.10 (macOS ships 3.9) have no tomllib; tomli 2.0.1 is the library it was made from."""

try:
    import tomllib
except ModuleNotFoundError:
    from ._vendor import tomli as tomllib  # noqa: F401
