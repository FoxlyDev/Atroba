"""Compatibility entry point for the Atroba desktop application."""
try:
    from .Atroba import main
except ImportError:
    from Atroba import main

if __name__ == "__main__":
    main()
