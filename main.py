"""
Early Supporters Allocation - Weight Tracking

Groups (4 total, each 25%):
1. Unaudited MVP lenders / borrowers (12.5% each)
2. Unaudited beta lenders / borrowers (12.5% each)
3. SQUID voters (25%) - TODO
4. Early contributors (25%) - manual, equal weight

Output: results.json with address -> total_weight
"""

import json
import os
import itertools
import requests
from web3 import Web3
from collections import defaultdict
from dotenv import load_dotenv

load_dotenv()

# ============================================================================
# CONFIGURATION - FILL IN MANUALLY
# ============================================================================

RPC_URL = os.getenv("ETH_RPC_URL")

# ERC-4626 Vault addresses for lenders (one vault per phase)
MVP_LENDER_VAULT = "0x1Ee6DB6b89fbf07489ec4cDAe89b82C97c7c53eA"
BETA_LENDER_VAULT = "0x69671A4dA351b64026302f6aC24827620c3C7665"

# Trove Manager addresses for borrowers
MVP_TROVE_MANAGER = "0x36e9EE7A0CE154CC1e379A7c0231FA19C0b41c1f"
BETA_TROVE_MANAGER = "0xC1296a0084702b72CfD465ff1eF11b8283DABaec"

# Block ranges for each phase
MVP_START_BLOCK = 23655984
MVP_END_BLOCK = 24163716

BETA_START_BLOCK = 24147629
BETA_END_BLOCK = 24214744

# Early contributors (equal weight for all)
EARLY_CONTRIBUTORS = [
    "0xccBF601eB2f5AA2D5d68b069610da6F1627D485d",
    "0xac844ADA82F3d0241533d827ebF84deb89617792",
    "0xB1d693B77232D88a3C9467eD5619FfE79E80BCCc",
]

# ============================================================================
# ERC-20 Transfer event ABI (ERC-4626 inherits from ERC-20)
# ============================================================================

TRANSFER_EVENT_ABI = {
    "anonymous": False,
    "inputs": [
        {"indexed": True, "name": "from", "type": "address"},
        {"indexed": True, "name": "to", "type": "address"},
        {"indexed": False, "name": "value", "type": "uint256"},
    ],
    "name": "Transfer",
    "type": "event",
}

ERC20_ABI = [TRANSFER_EVENT_ABI]

# MVP version (trove_owner field)
OPEN_TROVE_MVP_ABI = {
    "anonymous": False,
    "inputs": [
        {"indexed": False, "name": "trove_id", "type": "uint256"},
        {"indexed": False, "name": "trove_owner", "type": "address"},
        {"indexed": False, "name": "collateral_amount", "type": "uint256"},
        {"indexed": False, "name": "debt_amount", "type": "uint256"},
        {"indexed": False, "name": "upfront_fee", "type": "uint256"},
        {"indexed": False, "name": "annual_interest_rate", "type": "uint256"},
    ],
    "name": "OpenTrove",
    "type": "event",
}

# Beta version (owner field, indexed)
OPEN_TROVE_BETA_ABI = {
    "anonymous": False,
    "inputs": [
        {"indexed": True, "name": "trove_id", "type": "uint256"},
        {"indexed": True, "name": "owner", "type": "address"},
        {"indexed": False, "name": "collateral_amount", "type": "uint256"},
        {"indexed": False, "name": "debt_amount", "type": "uint256"},
        {"indexed": False, "name": "upfront_fee", "type": "uint256"},
        {"indexed": False, "name": "annual_interest_rate", "type": "uint256"},
    ],
    "name": "OpenTrove",
    "type": "event",
}

TROVE_MANAGER_MVP_ABI = [OPEN_TROVE_MVP_ABI]
TROVE_MANAGER_BETA_ABI = [OPEN_TROVE_BETA_ABI]

# ============================================================================
# LENDER TRACKING (Time-Weighted Balance)
# ============================================================================


def get_time_weighted_balances(w3: Web3, vault_address: str, start_block: int, end_block: int) -> dict[str, float]:
    """
    Calculate time-weighted balances for all holders of an ERC-4626 vault.

    Returns: {address: time_weighted_balance}
    """
    if not vault_address or start_block == 0 or end_block == 0:
        return {}

    vault = w3.eth.contract(address=Web3.to_checksum_address(vault_address), abi=ERC20_ABI)

    # Get all Transfer events in the range
    transfer_filter = vault.events.Transfer.create_filter(
        from_block=start_block,
        to_block=end_block
    )
    events = transfer_filter.get_all_entries()

    # Sort by block number
    events = sorted(events, key=lambda e: (e["blockNumber"], e["transactionIndex"], e["logIndex"]))

    # Track balances over time
    balances: dict[str, int] = defaultdict(int)
    last_block = start_block
    time_weighted: dict[str, float] = defaultdict(float)

    for event in events:
        block = event["blockNumber"]

        # Accumulate time-weighted balance for blocks since last event
        if block > last_block:
            blocks_held = block - last_block
            for addr, bal in balances.items():
                if bal > 0:
                    time_weighted[addr] += bal * blocks_held

        # Update balances
        sender = event["args"]["from"]
        receiver = event["args"]["to"]
        value = event["args"]["value"]

        if sender != "0x0000000000000000000000000000000000000000":
            balances[sender] -= value
        if receiver != "0x0000000000000000000000000000000000000000":
            balances[receiver] += value

        last_block = block

    # Account for remaining blocks until end_block
    if end_block > last_block:
        blocks_held = end_block - last_block
        for addr, bal in balances.items():
            if bal > 0:
                time_weighted[addr] += bal * blocks_held

    return dict(time_weighted)


def calculate_lender_weights(w3: Web3, vault: str, start_block: int, end_block: int) -> dict[str, float]:
    """
    Calculate time-weighted balances for a vault and normalize.

    Returns: {address: normalized_weight} where weights sum to 1.0
    """
    if not vault:
        return {}

    print(f"  Processing vault: {vault}")
    twb = get_time_weighted_balances(w3, vault, start_block, end_block)

    # Normalize to sum to 1.0
    total = sum(twb.values())
    if total == 0:
        return {}

    return {addr: w / total for addr, w in twb.items()}


# ============================================================================
# BORROWER TRACKING (Equal weight for all who opened a trove)
# ============================================================================


def get_trove_owners(
    w3: Web3, trove_manager: str, abi: list, owner_field: str, start_block: int, end_block: int
) -> set[str]:
    """
    Get all addresses that opened a trove in the given block range.
    """
    if not trove_manager or start_block == 0 or end_block == 0:
        return set()

    contract = w3.eth.contract(address=Web3.to_checksum_address(trove_manager), abi=abi)

    event_filter = contract.events.OpenTrove.create_filter(
        from_block=start_block,
        to_block=end_block
    )
    events = event_filter.get_all_entries()

    return {event["args"][owner_field] for event in events}


def calculate_borrower_weights(
    w3: Web3, trove_manager: str, abi: list, owner_field: str, start_block: int, end_block: int
) -> dict[str, float]:
    """
    Equal weight for all addresses that opened a trove.
    """
    print(f"  Processing trove manager: {trove_manager}")
    owners = get_trove_owners(w3, trove_manager, abi, owner_field, start_block, end_block)

    if not owners:
        return {}

    weight = 1.0 / len(owners)
    return {addr: weight for addr in owners}


# ============================================================================
# SQUID VOTERS (Vibe Building VP from Snapshot)
# ============================================================================

SNAPSHOT_API = "https://hub.snapshot.org/graphql"
SNAPSHOT_SPACE = "leviathannews.eth"


def normalize_address(address: str) -> str:
    """Normalize ethereum address to lowercase."""
    if not address:
        return address
    if address.startswith("0x") or address.startswith("0X"):
        return "0x" + address[2:].lower()
    return "0x" + address.lower()


def discover_vibe_building_proposals() -> list[dict]:
    """Find all proposals with 'Vibe Building' choice."""
    query = """
    query Proposals($space: String!, $first: Int!, $skip: Int!) {
      proposals(
        first: $first,
        skip: $skip,
        where: { space: $space },
        orderBy: "created",
        orderDirection: desc
      ) {
        id
        title
        choices
        created
      }
    }
    """

    vibe_proposals = []
    skip = 0
    page_size = 100

    while True:
        variables = {"space": SNAPSHOT_SPACE, "first": page_size, "skip": skip}
        try:
            res = requests.post(SNAPSHOT_API, json={"query": query, "variables": variables})
            res.raise_for_status()
            data = res.json()

            if "errors" in data:
                print(f"  GraphQL errors: {data['errors']}")
                break

            proposals = data.get("data", {}).get("proposals", [])
            if not proposals:
                break

            for p in proposals:
                choices = p.get("choices", [])
                for i, choice in enumerate(choices, start=1):
                    if choice.strip().lower() == "vibe building":
                        vibe_proposals.append({
                            "id": p["id"],
                            "title": p.get("title", "Unknown"),
                            "vibe_building_index": i,
                        })
                        break

            if len(proposals) < page_size:
                break
            skip += page_size

        except Exception as e:
            print(f"  Error fetching proposals: {e}")
            break

    return vibe_proposals


def fetch_votes_for_proposal(proposal_id: str):
    """Fetch all votes for a proposal."""
    query = """
    query Votes($skip: Int!, $proposal: String!) {
      votes(first: 1000, skip: $skip, where:{proposal: $proposal}) {
        voter vp choice
      }
    }
    """

    for skip in itertools.count(step=1000):
        try:
            res = requests.post(SNAPSHOT_API, json={
                "query": query,
                "variables": {"skip": skip, "proposal": proposal_id}
            })
            res.raise_for_status()
            data = res.json()

            if "errors" in data:
                break

            votes = data["data"]["votes"]
            if not votes:
                break

            yield from votes

        except Exception:
            break


def calculate_vibe_vp(vote: dict, vibe_choice_index: int) -> float:
    """Calculate VP allocated to Vibe Building from a vote."""
    try:
        total_vp = float(vote.get("vp", 0))
    except (TypeError, ValueError):
        return 0

    choice = vote.get("choice")

    # Weighted voting: choice is a dict like {"1": 5, "9": 3}
    if isinstance(choice, dict):
        total_weight = sum(float(w) for w in choice.values())
        if total_weight == 0:
            return 0
        vibe_weight = float(choice.get(str(vibe_choice_index), 0))
        return (vibe_weight / total_weight) * total_vp

    # Single choice
    if isinstance(choice, int) and choice == vibe_choice_index:
        return total_vp
    if isinstance(choice, str):
        try:
            if int(choice) == vibe_choice_index:
                return total_vp
        except ValueError:
            pass

    return 0


def calculate_squid_voter_weights() -> dict[str, float]:
    """
    Calculate weights based on Vibe Building VP from Snapshot votes.
    """
    print("  Discovering Vibe Building proposals...")
    proposals = discover_vibe_building_proposals()
    print(f"  Found {len(proposals)} proposals with Vibe Building")

    if not proposals:
        return {}

    # Aggregate Vibe Building VP per voter
    voter_vp: dict[str, float] = defaultdict(float)

    for p in proposals:
        proposal_id = p["id"]
        vibe_idx = p["vibe_building_index"]

        for vote in fetch_votes_for_proposal(proposal_id):
            vibe_vp = calculate_vibe_vp(vote, vibe_idx)
            if vibe_vp > 0:
                voter_addr = normalize_address(vote["voter"])
                voter_vp[voter_addr] += vibe_vp

    # Normalize to sum to 1.0
    total = sum(voter_vp.values())
    if total == 0:
        return {}

    print(f"  Found {len(voter_vp)} unique Vibe Building voters")
    return {addr: vp / total for addr, vp in voter_vp.items()}


# ============================================================================
# EARLY CONTRIBUTORS (Manual, Equal Weight)
# ============================================================================


def calculate_contributor_weights() -> dict[str, float]:
    """
    Equal weight for all early contributors.
    """
    if not EARLY_CONTRIBUTORS:
        return {}
    weight = 1.0 / len(EARLY_CONTRIBUTORS)
    return {addr: weight for addr in EARLY_CONTRIBUTORS}


# ============================================================================
# HELPERS
# ============================================================================


def to_percent(weights: dict[str, float]) -> dict[str, float]:
    """Convert decimal weights to percentages with 0.1% precision, excluding zeros."""
    return {addr: pct for addr, w in weights.items() if (pct := round(w * 100, 1)) > 0}


# ============================================================================
# MAIN
# ============================================================================


def main():
    print("Early Supporters Allocation\n")

    if not RPC_URL:
        print("Error: ETH_RPC_URL not set in .env")
        return

    w3 = Web3(Web3.HTTPProvider(RPC_URL))
    if not w3.is_connected():
        print("Error: Cannot connect to RPC")
        return

    print(f"Connected to chain ID: {w3.eth.chain_id}\n")

    # Calculate weights for each group
    print("Calculating MVP lender weights...")
    mvp_lenders = calculate_lender_weights(w3, MVP_LENDER_VAULT, MVP_START_BLOCK, MVP_END_BLOCK)

    print("Calculating Beta lender weights...")
    beta_lenders = calculate_lender_weights(w3, BETA_LENDER_VAULT, BETA_START_BLOCK, BETA_END_BLOCK)

    print("Calculating MVP borrower weights...")
    mvp_borrowers = calculate_borrower_weights(
        w3, MVP_TROVE_MANAGER, TROVE_MANAGER_MVP_ABI, "trove_owner", MVP_START_BLOCK, MVP_END_BLOCK
    )

    print("Calculating Beta borrower weights...")
    beta_borrowers = calculate_borrower_weights(
        w3, BETA_TROVE_MANAGER, TROVE_MANAGER_BETA_ABI, "owner", BETA_START_BLOCK, BETA_END_BLOCK
    )

    print("Calculating SQUID voter weights...")
    squid_voters = calculate_squid_voter_weights()

    print("Calculating early contributor weights...")
    contributors = calculate_contributor_weights()

    # Group allocations (each 25% of total)
    GROUP_WEIGHT = 0.25
    LENDER_SHARE = 0.125  # 12.5% each (MVP lenders, Beta lenders)
    BORROWER_SHARE = 0.125  # 12.5% each (MVP borrowers, Beta borrowers)

    # Aggregate final weights
    final_weights: dict[str, float] = defaultdict(float)
    breakdown: dict[str, dict[str, float]] = {
        "mvp_lenders": {},
        "beta_lenders": {},
        "mvp_borrowers": {},
        "beta_borrowers": {},
        "squid_voters": {},
        "early_contributors": {},
    }

    for addr, w in mvp_lenders.items():
        final_weights[addr] += w * LENDER_SHARE
        breakdown["mvp_lenders"][addr] = w * LENDER_SHARE

    for addr, w in beta_lenders.items():
        final_weights[addr] += w * LENDER_SHARE
        breakdown["beta_lenders"][addr] = w * LENDER_SHARE

    for addr, w in mvp_borrowers.items():
        final_weights[addr] += w * BORROWER_SHARE
        breakdown["mvp_borrowers"][addr] = w * BORROWER_SHARE

    for addr, w in beta_borrowers.items():
        final_weights[addr] += w * BORROWER_SHARE
        breakdown["beta_borrowers"][addr] = w * BORROWER_SHARE

    for addr, w in squid_voters.items():
        final_weights[addr] += w * GROUP_WEIGHT
        breakdown["squid_voters"][addr] = w * GROUP_WEIGHT

    for addr, w in contributors.items():
        final_weights[addr] += w * GROUP_WEIGHT
        breakdown["early_contributors"][addr] = w * GROUP_WEIGHT

    # Output (convert to percentages with 0.1% precision)
    results = {
        "total_weights": to_percent(final_weights),
        "breakdown": {k: to_percent(v) for k, v in breakdown.items()},
    }

    with open("results.json", "w") as f:
        json.dump(results, f, indent=2)

    print(f"\nResults written to results.json")
    print(f"Total unique addresses: {len(final_weights)}")


if __name__ == "__main__":
    main()
