"""Entrypoint for the bat analysis service container."""

from silvasonic.bats.service import BatsService


def main() -> None:
    """Instantiate and start the bat analysis service."""
    svc = BatsService()
    svc.start()


if __name__ == "__main__":
    main()
