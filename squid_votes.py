#!/usr/bin/env python3
"""
Vibe Building Show Report
=========================

Generates a report of all Snapshot voters who allocated VP to "Vibe Building"
across the DAO's monthly SQUID Drop proposals.

The script auto-discovers proposals in the leviathannews.eth Snapshot space that
include a "Vibe Building" choice, fetches all votes, calculates per-voter VP
allocations, and outputs a per-month breakdown plus aggregate totals as CSV.

Uses prod DB (via DB_CONN_STRING) — same pattern as manage_bot_hq_crew.py.

Usage:
    python squiddrop/vibe_building_report.py
    python squiddrop/vibe_building_report.py --month 2026-01
    python squiddrop/vibe_building_report.py --output reports/vibe.csv
"""

import os
import sys
import re
import csv
import argparse
import logging
from datetime import datetime

import requests
from dotenv import load_dotenv

# Setup Django integration for model access
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Load environment variables FIRST
load_dotenv()

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'leviathan.settings')

# Import reusable functions from enhanced_dao_vote_ripper (safe — no django.setup() at import)
from squiddrop.enhanced_dao_vote_ripper import (
    normalize_ethereum_address,
    fetch_all_votes_for_proposal,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

SNAPSHOT_API = "https://hub.snapshot.org/graphql"
SNAPSHOT_SPACE = "leviathannews.eth"


# ---------------------------------------------------------------------------
# Production DB setup (copied from manage_bot_hq_crew.py)
# ---------------------------------------------------------------------------

def setup_prod_db():
    """Configure Django to use the production database via DB_CONN_STRING."""
    import django

    db_conn_string = os.getenv('DB_CONN_STRING')
    if not db_conn_string:
        logger.error("DB_CONN_STRING environment variable not found.")
        sys.exit(1)

    match = re.match(r'postgresql://([^:]+):([^@]+)@([^:]+):(\d+)/([^?]+)', db_conn_string)
    if match:
        user, password, host, port, database = match.groups()
        os.environ['POSTGRE_USER'] = user
        os.environ['POSTGRE_PASS'] = password
        os.environ['POSTGRE_HOST'] = host
        os.environ['POSTGRE_PORT'] = port
        os.environ['POSTGRE_DBNAME'] = database
        os.environ['MODE'] = 'production'
        logger.info(f"Configured Django to use production database: {host}:{port}/{database}")

    try:
        django.setup()
    except Exception as e:
        logger.warning(f"Django setup warning: {e}")


# ---------------------------------------------------------------------------
# Discover proposals with "Vibe Building" choice
# ---------------------------------------------------------------------------

def discover_vibe_building_proposals(start_ts=None, end_ts=None):
    """
    Query Snapshot GraphQL API to find all proposals in leviathannews.eth
    that include a "Vibe Building" choice. Paginates to catch all proposals.

    Returns list of dicts: {id, title, choices, type, created, vibe_building_index}
    where vibe_building_index is 1-based (Snapshot convention).
    """
    query = """
    query Proposals($space: String!, $first: Int!, $skip: Int!, $start: Int, $end: Int) {
      proposals(
        first: $first,
        skip: $skip,
        where: { space: $space, created_gte: $start, created_lt: $end },
        orderBy: "created",
        orderDirection: desc
      ) {
        id
        title
        choices
        type
        created
      }
    }
    """

    vibe_proposals = []
    skip = 0
    page_size = 100

    while True:
        variables = {
            "space": SNAPSHOT_SPACE,
            "first": page_size,
            "skip": skip,
        }
        if start_ts is not None:
            variables["start"] = start_ts
        if end_ts is not None:
            variables["end"] = end_ts

        try:
            res = requests.post(SNAPSHOT_API, json={"query": query, "variables": variables})
            res.raise_for_status()
            data = res.json()

            if 'errors' in data:
                logger.error(f"GraphQL errors: {data['errors']}")
                break

            proposals = data.get("data", {}).get("proposals", [])
            if not proposals:
                break

            for p in proposals:
                choices = p.get("choices", [])
                # Case-insensitive search for "Vibe Building"
                vibe_index = None
                for i, choice in enumerate(choices, start=1):
                    if choice.strip().lower() == "vibe building":
                        vibe_index = i
                        break

                if vibe_index is not None:
                    vibe_proposals.append({
                        "id": p["id"],
                        "title": p.get("title", "Unknown"),
                        "choices": choices,
                        "type": p.get("type"),
                        "created": p.get("created"),
                        "vibe_building_index": vibe_index,
                    })

            if len(proposals) < page_size:
                break
            skip += page_size

        except Exception as e:
            logger.error(f"Error fetching proposals: {e}")
            break

    # Sort by created ascending (oldest first) for chronological display
    vibe_proposals.sort(key=lambda p: p.get("created", 0))
    return vibe_proposals


# ---------------------------------------------------------------------------
# User database with display_name
# ---------------------------------------------------------------------------

def get_user_database_with_display_name():
    """
    Load all users with ethereum addresses into a lookup dict.
    Extends the pattern from enhanced_dao_vote_ripper.get_user_database()
    by including display_name.
    """
    from bot.models import User

    users = User.objects.all().values(
        'id', 'telegram_account', 'ethereum_address', 'username', 'display_name'
    )

    eth_to_user = {}
    for user in users:
        if user['ethereum_address']:
            normalized_eth = normalize_ethereum_address(user['ethereum_address'])
            # Keep the most recent user if duplicate addresses exist
            if normalized_eth not in eth_to_user or user['id'] > eth_to_user[normalized_eth]['id']:
                eth_to_user[normalized_eth] = user

    return eth_to_user


# ---------------------------------------------------------------------------
# Calculate Vibe Building VP from a single vote
# ---------------------------------------------------------------------------

def calculate_vibe_building_vp(vote, vibe_choice_index):
    """
    Calculate how much VP a voter allocated to Vibe Building.

    Args:
        vote: dict with 'choice' and 'vp' from Snapshot API
        vibe_choice_index: 1-based index of "Vibe Building" in the proposal choices

    Returns:
        (vibe_vp, total_vp, weight_percentage) tuple.
        weight_percentage is 0-100 scale.
    """
    try:
        total_vp = float(vote.get('vp', 0))
    except (TypeError, ValueError):
        total_vp = 0

    choice = vote.get('choice')

    # Weighted voting: choice is a dict like {"1": 5, "9": 3, ...}
    if isinstance(choice, dict):
        total_weight = sum(float(w) for w in choice.values())
        if total_weight == 0:
            return (0, total_vp, 0)

        # Choice keys are string integers in weighted votes
        vibe_weight = float(choice.get(str(vibe_choice_index), 0))
        weight_pct = (vibe_weight / total_weight) * 100
        vibe_vp = (vibe_weight / total_weight) * total_vp
        return (vibe_vp, total_vp, weight_pct)

    # Single choice: choice is an int
    if isinstance(choice, int):
        if choice == vibe_choice_index:
            return (total_vp, total_vp, 100)
        return (0, total_vp, 0)

    # Single choice as string
    if isinstance(choice, str):
        try:
            choice_int = int(choice)
            if choice_int == vibe_choice_index:
                return (total_vp, total_vp, 100)
            return (0, total_vp, 0)
        except ValueError:
            pass

    # Unknown format
    logger.warning(f"Unhandled choice format for voter {vote.get('voter', '?')}: {type(choice)} = {choice}")
    return (0, total_vp, 0)


# ---------------------------------------------------------------------------
# Main report generation
# ---------------------------------------------------------------------------

def generate_vibe_building_report(month_filter=None, output_path=None):
    """
    Generate the Vibe Building report.

    Args:
        month_filter: optional "YYYY-MM" string to restrict to a single month
        output_path: optional CSV output path (default: timestamped file)
    """
    # 1. Setup prod DB
    setup_prod_db()

    # 2. Determine time range
    start_ts = None
    end_ts = None
    if month_filter:
        try:
            year, month = map(int, month_filter.split('-'))
            # Start of month as Unix timestamp
            start_dt = datetime(year, month, 1)
            # Start of next month
            if month == 12:
                end_dt = datetime(year + 1, 1, 1)
            else:
                end_dt = datetime(year, month + 1, 1)
            start_ts = int(start_dt.timestamp())
            end_ts = int(end_dt.timestamp())
            logger.info(f"Filtering proposals: {month_filter} ({start_ts} - {end_ts})")
        except ValueError:
            logger.error(f"Invalid month format: {month_filter}. Use YYYY-MM.")
            sys.exit(1)

    # 3. Discover Vibe Building proposals
    print(f"\n🦑 Vibe Building Show Report")
    print("━" * 50)
    print(f"Discovering proposals in {SNAPSHOT_SPACE}...")

    proposals = discover_vibe_building_proposals(start_ts, end_ts)
    if not proposals:
        print("No proposals with 'Vibe Building' choice found.")
        return

    print(f"Found {len(proposals)} proposal(s) with Vibe Building:\n")
    for p in proposals:
        created_str = datetime.fromtimestamp(p['created']).strftime('%Y-%m-%d') if p.get('created') else '?'
        print(f"  [{created_str}] {p['title']}")
        print(f"    Vibe Building = choice #{p['vibe_building_index']} of {len(p['choices'])}")

    # 4. Load user database
    print(f"\nLoading user database...")
    eth_to_user = get_user_database_with_display_name()
    print(f"  {len(eth_to_user)} users with ethereum addresses")

    # 5. Process each proposal
    # voter_address -> {aggregated data + per-proposal data}
    voter_agg = {}
    proposal_slugs = []  # for CSV column naming

    for p in proposals:
        proposal_id = p['id']
        title = p['title']
        vibe_idx = p['vibe_building_index']
        created_str = datetime.fromtimestamp(p['created']).strftime('%Y-%m') if p.get('created') else 'unknown'
        slug = created_str  # e.g. "2025-10"
        proposal_slugs.append(slug)

        print(f"\nProcessing: {title} ({slug})...")
        votes = list(fetch_all_votes_for_proposal(proposal_id, title))

        proposal_vibe_total = 0
        proposal_vibe_voters = 0

        for vote in votes:
            vibe_vp, total_vp, weight_pct = calculate_vibe_building_vp(vote, vibe_idx)
            if vibe_vp <= 0:
                continue

            voter_addr = normalize_ethereum_address(vote['voter'])
            proposal_vibe_total += vibe_vp
            proposal_vibe_voters += 1

            if voter_addr not in voter_agg:
                voter_agg[voter_addr] = {
                    'voter_address': voter_addr,
                    'total_vibe_vp': 0,
                    'total_vp': 0,
                    'proposal_count': 0,
                }

            voter_agg[voter_addr]['total_vibe_vp'] += vibe_vp
            voter_agg[voter_addr]['total_vp'] += total_vp
            voter_agg[voter_addr]['proposal_count'] += 1
            voter_agg[voter_addr][f'vibe_vp_{slug}'] = vibe_vp
            voter_agg[voter_addr][f'weight_pct_{slug}'] = round(weight_pct, 2)

        print(f"  Vibe Building total: {proposal_vibe_total:,.0f} VP from {proposal_vibe_voters} voters")

    # 6. Match voters to users and compute overall percentage
    for addr, data in voter_agg.items():
        user = eth_to_user.get(addr)
        data['telegram_account'] = user['telegram_account'] if user else ''
        data['display_name'] = user['display_name'] if user else ''

        if data['total_vp'] > 0:
            data['overall_vibe_pct'] = round((data['total_vibe_vp'] / data['total_vp']) * 100, 2)
        else:
            data['overall_vibe_pct'] = 0

    # 7. Sort by total Vibe Building VP descending
    sorted_voters = sorted(voter_agg.values(), key=lambda x: x['total_vibe_vp'], reverse=True)

    # 8. Print aggregate summary
    total_unique = len(sorted_voters)
    grand_total_vibe = sum(v['total_vibe_vp'] for v in sorted_voters)
    matched_count = sum(1 for v in sorted_voters if v['telegram_account'])

    print(f"\n{'━' * 50}")
    print(f"AGGREGATE SUMMARY")
    print(f"{'━' * 50}")
    print(f"  Total unique Vibe Building voters: {total_unique}")
    print(f"  Matched to user database:          {matched_count}")
    print(f"  Grand total Vibe Building VP:      {grand_total_vibe:,.0f}")
    print(f"  Proposals included:                {len(proposals)}")

    print(f"\n  TOP 10 VIBE BUILDING SUPPORTERS:")
    print(f"  {'#':>3}  {'Voter':<20} {'Vibe VP':>12}  {'Vibe %':>7}  {'Proposals':>9}")
    print(f"  {'─' * 60}")
    for i, v in enumerate(sorted_voters[:10], 1):
        display = v['telegram_account'] or v['display_name'] or v['voter_address'][:12] + '...'
        if v['telegram_account']:
            display = f"@{display}"
        print(f"  {i:>3}  {display:<20} {v['total_vibe_vp']:>12,.0f}  {v['overall_vibe_pct']:>6.1f}%  {v['proposal_count']:>9}")

    # 9. Write CSV
    if output_path is None:
        output_path = f"vibe_building_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

    # Ensure output directory exists
    output_dir = os.path.dirname(output_path)
    if output_dir and not os.path.exists(output_dir):
        os.makedirs(output_dir)

    # Build column list
    base_cols = [
        'voter_address', 'telegram_account', 'display_name',
        'total_vibe_vp', 'total_vp', 'overall_vibe_pct', 'proposal_count',
    ]
    per_proposal_cols = []
    for slug in proposal_slugs:
        per_proposal_cols.append(f'vibe_vp_{slug}')
        per_proposal_cols.append(f'weight_pct_{slug}')
    all_cols = base_cols + per_proposal_cols

    with open(output_path, 'w', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=all_cols, extrasaction='ignore')
        writer.writeheader()
        for row in sorted_voters:
            # Fill missing per-proposal columns with 0
            for slug in proposal_slugs:
                row.setdefault(f'vibe_vp_{slug}', 0)
                row.setdefault(f'weight_pct_{slug}', 0)
            writer.writerow(row)

    print(f"\nCSV written to: {output_path}")
    print(f"  {len(sorted_voters)} rows, {len(all_cols)} columns")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Generate Vibe Building VP report from Snapshot proposals.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python squiddrop/vibe_building_report.py                  # All-time report\n"
            "  python squiddrop/vibe_building_report.py --month 2026-01  # January 2026 only\n"
            "  python squiddrop/vibe_building_report.py --output reports/vibe.csv\n"
        ),
    )
    parser.add_argument(
        '--month', type=str, default=None,
        help='Restrict to proposals created in this month (YYYY-MM format).',
    )
    parser.add_argument(
        '--output', '-o', type=str, default=None,
        help='Output CSV file path (default: timestamped file in current directory).',
    )
    args = parser.parse_args()

    generate_vibe_building_report(month_filter=args.month, output_path=args.output)


if __name__ == '__main__':
    main()
