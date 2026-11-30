"""Explicit activation and offline closed-month publication. No workspace access."""
import argparse

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("activate", "publish-closed-months"))
    parser.parse_args()
    parser.error("Live survey publication is disabled pending organization integration and live release acceptance.")


if __name__ == "__main__":
    main()
