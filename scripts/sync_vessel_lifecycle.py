#!/usr/bin/env python3
"""Compatibility command for old schedules. Only confirmed events change a call."""
import argparse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    if parser.parse_args().apply:
        parser.error("Record a confirmed arrival or departure through Super Admin.")
    print("No estimate-based transitions are available.")


if __name__ == "__main__":
    main()
