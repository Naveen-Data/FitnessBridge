import argparse
from datetime import date

from zepp_sync import import_chart_range


def main():
    parser = argparse.ArgumentParser(description="Backfill Zepp stress and training-load chart data")
    parser.add_argument("--from-date", required=True, type=date.fromisoformat)
    parser.add_argument("--to-date", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    if args.to_date < args.from_date:
        parser.error("--to-date must be on or after --from-date")
    result = import_chart_range(args.from_date, args.to_date)
    print(f"Imported {result['stressDays']} stress days and {result['trainingLoadDays']} training-load days.")


if __name__ == "__main__":
    main()
