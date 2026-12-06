"""Entrypoint for profiles in the daemon-owned parser sandbox."""
from .connectors.data_profile import isolated_profile

if __name__ == "__main__":
    isolated_profile()
