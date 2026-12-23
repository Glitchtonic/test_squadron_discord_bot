#!/usr/bin/env python3
"""
Startup script for the Discord bot.

Usage:
  python start_bot.py
"""

import subprocess
import sys


def main():
    """Main entry point for bot startup."""
    subprocess.run([sys.executable, "bot.py"], check=False)


if __name__ == "__main__":
    main()
