#!/usr/bin/env python3
"""
Enhanced Snapshot Vote Ripper for Squid Drop
============================================

This script rips votes from multiple Snapshot proposals and matches them against
our user database to show which users voted in which proposals.

Usage:
    python enhanced_dao_vote_ripper.py [--help]

Features:
- Multiple proposal support
- Automatic choice name detection from Snapshot API
- Telegram address matching
- CSV export with vote status columns
- Django ORM integration

The script automatically fetches proposal details from Snapshot API to get
the actual choice names (e.g., "News", "Dev", "Social") instead of using
hard-coded mappings. This makes it work with any proposal structure.
"""

import os
import sys
import django
import requests
import csv
import itertools
import argparse
import re
from datetime import datetime
from urllib.parse import urlparse

# Add the project root to Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Configuration
SNAPSHOT_API = "https://hub.snapshot.org/graphql"

# Default proposals (can be overridden by command line arguments)
DEFAULT_PROPOSALS = {
    "proposal": "0xff17fd3a8f7b54130f70e1f202f6d9df80c682dedcf9a3355b01516f2e6034d3"
}

def extract_proposal_id(input_string):
    """Extract proposal ID from either a direct ID or a Snapshot URL."""
    if not input_string:
        return None
    
    # If it's already a proposal ID (starts with 0x and is 66 chars), return as-is
    if input_string.startswith('0x') and len(input_string) == 66:
        return input_string
    
    # Try to extract from URL patterns
    url_patterns = [
        # snapshot.org patterns
        r'snapshot\.org/#/[^/]+/proposal/([0-9a-fA-Fx]+)',  # snapshot.org/#/space/proposal/0x...
        r'snapshot\.org/proposal/([0-9a-fA-Fx]+)',          # snapshot.org/proposal/0x...
        
        # snapshot.box patterns (and other snapshot domains)
        r'snapshot\.box/#/s:[^/]+/proposal/([0-9a-fA-Fx]+)', # snapshot.box/#/s:space.eth/proposal/0x...
        r'snapshot\.box/#/[^/]+/proposal/([0-9a-fA-Fx]+)',  # snapshot.box/#/space/proposal/0x...
        r'snapshot\.box/proposal/([0-9a-fA-Fx]+)',          # snapshot.box/proposal/0x...
        
        # Generic patterns for any snapshot domain
        r'snapshot\.[^/]+/#/s:[^/]+/proposal/([0-9a-fA-Fx]+)', # snapshot.domain/#/s:space.eth/proposal/0x...
        r'snapshot\.[^/]+/#/[^/]+/proposal/([0-9a-fA-Fx]+)',   # snapshot.domain/#/space/proposal/0x...
        r'snapshot\.[^/]+/proposal/([0-9a-fA-Fx]+)',           # snapshot.domain/proposal/0x...
        
        # Generic proposal pattern
        r'proposal/([0-9a-fA-Fx]+)',                        # .../proposal/0x...
    ]
    
    for pattern in url_patterns:
        match = re.search(pattern, input_string)
        if match:
            proposal_id = match.group(1)
            # Ensure it starts with 0x
            if not proposal_id.startswith('0x'):
                proposal_id = '0x' + proposal_id
            return proposal_id
    
    # If no pattern matches, assume it's a direct proposal ID
    if not input_string.startswith('0x'):
        input_string = '0x' + input_string
    
    return input_string

def normalize_ethereum_address(address):
    """Normalize ethereum address to lowercase to prevent case-sensitive duplicates."""
    if not address:
        return address
    if address.startswith('0x') or address.startswith('0X'):
        return '0x' + address[2:].lower()
    else:
        return '0x' + address.lower()

def fetch_proposal_details(proposal_id):
    """Fetch proposal details including choice names from Snapshot API."""
    query = """
    query Proposal($id: String!) {
      proposal(id: $id) {
        id
        title
        choices
        type
      }
    }
    """
    
    try:
        res = requests.post(SNAPSHOT_API, json={
            "query": query,
            "variables": {"id": proposal_id}
        })
        res.raise_for_status()
        
        data = res.json()
        if 'errors' in data:
            print(f"Warning: Could not fetch proposal details: {data['errors']}")
            return None
        
        proposal = data.get("data", {}).get("proposal")
        if proposal:
            return {
                'id': proposal.get('id'),
                'title': proposal.get('title'),
                'choices': proposal.get('choices', []),
                'type': proposal.get('type')
            }
        return None
    except Exception as e:
        print(f"Warning: Error fetching proposal details: {e}")
        return None

def fetch_all_votes_for_proposal(proposal_id, proposal_name):
    """Fetch all votes for a specific proposal."""
    query = """
    query Votes($skip: Int!, $proposal: String!) {
      votes(first: 1000, skip: $skip,
            where:{proposal: $proposal}) {
        voter vp choice created
      }
    }
    """
    
    print(f"Fetching votes for {proposal_name} ({proposal_id})...")
    vote_count = 0
    
    for skip in itertools.count(step=1000):
        try:
            res = requests.post(SNAPSHOT_API, json={
                "query": query, 
                "variables": {"skip": skip, "proposal": proposal_id}
            })
            res.raise_for_status()
            
            data = res.json()
            if 'errors' in data:
                print(f"Error fetching votes: {data['errors']}")
                break
                
            votes = data["data"]["votes"]
            if not votes:
                break
                
            for vote in votes:
                vote['proposal_name'] = proposal_name
                vote['proposal_id'] = proposal_id
                vote_count += 1
                yield vote
                
        except Exception as e:
            print(f"Error fetching votes for {proposal_name}: {e}")
            break
    
    print(f"Fetched {vote_count} votes for {proposal_name}")

def get_user_database():
    """Get all users with their telegram and ethereum addresses."""
    from bot.models import User
    users = User.objects.all().values('id', 'telegram_account', 'ethereum_address', 'username')
    
    # Create lookup dictionaries
    eth_to_user = {}
    telegram_to_user = {}
    
    for user in users:
        if user['ethereum_address']:
            normalized_eth = normalize_ethereum_address(user['ethereum_address'])
            # Handle multiple users with same ethereum address by keeping the most recent one
            if normalized_eth not in eth_to_user or user['id'] > eth_to_user[normalized_eth]['id']:
                eth_to_user[normalized_eth] = user
            
        if user['telegram_account']:
            telegram_to_user[user['telegram_account']] = user
    
    return eth_to_user, telegram_to_user

def match_vote_to_user(vote, eth_to_user, telegram_to_user):
    """Match a vote to a user in our database."""
    voter_address = normalize_ethereum_address(vote['voter'])
    
    # Try to match by ethereum address first
    if voter_address in eth_to_user:
        return eth_to_user[voter_address]
    
    # If no direct match, we could add more sophisticated matching here
    # For example, checking if the voter address is in any user's ethereum_address field
    # with case-insensitive matching, etc.
    
    return None

def calculate_and_display_results(all_votes, choice_names=None):
    """Calculate and display final results with high precision.
    
    Args:
        all_votes: List of vote dictionaries
        choice_names: Optional dict mapping choice numbers (as strings) to names.
                     If None, will auto-detect from votes and use generic names.
    """
    print(f"\n📊 FINAL RESULTS:")
    print("=" * 60)
    
    # If choice_names not provided, create empty dict (will use choice numbers as fallback)
    if choice_names is None:
        choice_names = {}
    
    # Calculate totals by choice
    choice_totals = {}
    total_voting_power = 0
    
    for vote in all_votes:
        choice = vote['choice']
        vp = float(vote['vp'])
        
        # Handle different choice formats
        if isinstance(choice, dict):
            # For quadratic voting (weighted multi-choice), distribute voting power
            # The choice dict contains {choice_id: weight} pairs
            # In quadratic voting, the weights represent the actual vote counts
            # and the voting power is distributed proportionally
            total_weight = sum(float(w) for w in choice.values())
            if total_weight > 0:
                for choice_id, weight in choice.items():
                    choice_key = str(choice_id)
                    if choice_key not in choice_totals:
                        choice_totals[choice_key] = 0
                    # Distribute voting power proportionally based on weights
                    weight_ratio = float(weight) / total_weight
                    choice_totals[choice_key] += vp * weight_ratio
        else:
            # For single choice votes
            choice_key = str(choice)
            if choice_key not in choice_totals:
                choice_totals[choice_key] = 0
            choice_totals[choice_key] += vp
        
        total_voting_power += vp
    
    # Sort choices by voting power (descending)
    sorted_choices = sorted(choice_totals.items(), key=lambda x: x[1], reverse=True)
    
    print(f"{'Choice':<20} {'Voting Power':<15} {'Percentage':<15}")
    print("-" * 60)
    
    for choice, vp in sorted_choices:
        percentage = (vp / total_voting_power) * 100 if total_voting_power > 0 else 0
        
        # Format voting power (show millions with 'm' suffix for readability)
        if vp >= 1000000:
            vp_display = f"{vp/1000000:.1f}m"
        elif vp >= 1000:
            vp_display = f"{vp/1000:.1f}k"
        else:
            vp_display = f"{vp:.1f}"
        
        # Use choice name if available, otherwise use "Choice X" format
        if choice in choice_names:
            choice_display = choice_names[choice]
        else:
            choice_display = f"Choice {choice}"
        
        print(f"{choice_display:<20} {vp_display:<15} {percentage:.10f}%")
    
    print("-" * 60)
    print(f"{'TOTAL':<20} {total_voting_power/1000000:.1f}m{'':<9} 100.0000000000%")
    print("=" * 60)
    
    return choice_totals, total_voting_power

def main(proposals=None, output_path=None):
    """Main function to rip votes and create the enhanced CSV."""
    # Setup Django only when actually running the script
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'leviathan.settings')
    django.setup()
    
    from bot.models import User
    from django.db import models
    
    # Use provided proposals or default ones
    if proposals is None:
        proposals = DEFAULT_PROPOSALS
    
    print("🏴‍☠️ Starting Enhanced Snapshot Vote Ripper for Squid Drop!")
    print(f"Processing {len(proposals)} proposals...")
    
    # Get user database
    print("Loading user database...")
    eth_to_user, telegram_to_user = get_user_database()
    print(f"Loaded {len(eth_to_user)} users with ethereum addresses")
    print(f"Loaded {len(telegram_to_user)} users with telegram accounts")
    
    # Debug: Show some sample addresses
    print(f"\n🔍 Sample ethereum addresses in database:")
    count = 0
    for addr, user in eth_to_user.items():
        if count < 5:
            print(f"   {addr} -> @{user['telegram_account']} (ID: {user['id']})")
            count += 1
    
    # Debug: Check specific addresses you mentioned
    test_addresses = [
        "0xaba1320725b9623d9a3c0bd2ac8e23a78b99a37d",
        "0x82fe84c0cd6b6f79931a6ae447d00c31c75cccfa"
    ]
    print(f"\n🔍 Checking specific addresses:")
    for addr in test_addresses:
        normalized = normalize_ethereum_address(addr)
        if normalized in eth_to_user:
            user = eth_to_user[normalized]
            print(f"   ✅ FOUND: {normalized} -> @{user['telegram_account']} (ID: {user['id']})")
        else:
            print(f"   ❌ NOT FOUND: {normalized}")
    
    # Collect all votes and fetch proposal details for choice names
    all_votes = []
    proposal_details = {}
    choice_names = {}
    
    for proposal_name, proposal_id in proposals.items():
        # Fetch proposal details to get choice names
        print(f"Fetching proposal details for {proposal_name}...")
        details = fetch_proposal_details(proposal_id)
        if details:
            proposal_details[proposal_id] = details
            # Build choice_names dict: choice index (1-based) -> choice name
            for idx, choice_name in enumerate(details.get('choices', []), start=1):
                choice_names[str(idx)] = choice_name
            print(f"  Found {len(details.get('choices', []))} choices: {', '.join(details.get('choices', []))}")
        else:
            print(f"  Warning: Could not fetch proposal details, will use generic choice names")
        
        # Fetch votes
        votes = list(fetch_all_votes_for_proposal(proposal_id, proposal_name))
        all_votes.extend(votes)
    
    print(f"Total votes collected: {len(all_votes)}")
    
    # Display final results with high precision
    choice_totals, total_voting_power = calculate_and_display_results(all_votes, choice_names=choice_names)
    
    # Create a set of all unique voters
    unique_voters = set()
    for vote in all_votes:
        unique_voters.add(normalize_ethereum_address(vote['voter']))
    
    print(f"\nUnique voters: {len(unique_voters)}")
    
    # Create vote status for each voter
    voter_data = {}
    for voter in unique_voters:
        voter_data[voter] = {
            'voter_address': voter,
            'telegram_account': None,
            'ethereum_address': None,
            'username': None,
            'total_voting_power': 0,
            'total_votes': 0
        }
        
        # Add columns for each proposal
        for proposal_name in proposals.keys():
            voter_data[voter][f'voted_in_{proposal_name}'] = False
            voter_data[voter][f'choice_{proposal_name}'] = None
            voter_data[voter][f'vp_{proposal_name}'] = 0
    
    # Process votes and match to users
    matched_users = 0
    debug_count = 0
    for vote in all_votes:
        voter_address = normalize_ethereum_address(vote['voter'])
        proposal_name = vote['proposal_name']
        
        if voter_address in voter_data:
            voter_data[voter_address][f'voted_in_{proposal_name}'] = True
            voter_data[voter_address][f'choice_{proposal_name}'] = vote['choice']
            voter_data[voter_address][f'vp_{proposal_name}'] = float(vote['vp'])
            voter_data[voter_address]['total_voting_power'] += float(vote['vp'])
            voter_data[voter_address]['total_votes'] += 1
            
            # Try to match to our user database
            if voter_address in eth_to_user:
                user = eth_to_user[voter_address]
                voter_data[voter_address]['telegram_account'] = user['telegram_account']
                voter_data[voter_address]['ethereum_address'] = user['ethereum_address']
                voter_data[voter_address]['username'] = user['username']
                matched_users += 1
                
                # Debug: Show some matches
                if debug_count < 5:
                    print(f"   ✅ MATCHED: {voter_address} -> @{user['telegram_account']}")
                    debug_count += 1
    
    print(f"Matched {matched_users} voters to our user database")
    
    # Write to CSV
    if output_path:
        if os.path.isdir(output_path):
            # If it's a directory, create filename with timestamp
            output_file = os.path.join(output_path, f"enhanced_votes_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        else:
            # If it's a filename, use it directly
            output_file = output_path
    else:
        output_file = f"enhanced_votes_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    
    # Define CSV columns
    base_columns = [
        'voter_address', 'telegram_account', 'ethereum_address', 'username',
        'total_voting_power', 'total_votes'
    ]
    
    # Add proposal-specific columns
    proposal_columns = []
    for proposal_name in proposals.keys():
        proposal_columns.extend([
            f'voted_in_{proposal_name}',
            f'choice_{proposal_name}',
            f'vp_{proposal_name}'
        ])
    
    all_columns = base_columns + proposal_columns
    
    with open(output_file, "w", newline="", encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=all_columns)
        writer.writeheader()
        
        for voter_data_row in voter_data.values():
            writer.writerow(voter_data_row)
    
    print(f"✅ Enhanced CSV written to {output_file}")
    print(f"📊 Summary:")
    print(f"   - Total unique voters: {len(voter_data)}")
    print(f"   - Matched to our users: {matched_users}")
    print(f"   - Proposals processed: {len(proposals)}")
    
    # Show some sample data
    print(f"\n🔍 Sample of matched users:")
    matched_count = 0
    for voter_data_row in voter_data.values():
        if voter_data_row['telegram_account'] and matched_count < 5:
            print(f"   {voter_data_row['voter_address']} -> @{voter_data_row['telegram_account']}")
            matched_count += 1

def parse_arguments():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Enhanced Snapshot Vote Ripper for Squid Drop",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
This script rips votes from Snapshot proposals and matches them against
our user database to show which users voted in which proposals.

The script will:
1. Load all users from the database with their ethereum addresses and telegram accounts
2. Fetch votes from specified Snapshot proposals
3. Match voters to users in our database
4. Export results to a CSV file

Examples:
  # Use default proposal
  python enhanced_dao_vote_ripper.py
  
  # Specify a proposal by ID
  python enhanced_dao_vote_ripper.py --proposal 0xe20ae90c7b6a4858d0703db52b58f025a0fb45c98d2a6d0a3cd81c0420a4f7ce
  
  # Specify a proposal by URL (snapshot.org)
  python enhanced_dao_vote_ripper.py --proposal "https://snapshot.org/#/space/proposal/0xe20ae90c7b6a4858d0703db52b58f025a0fb45c98d2a6d0a3cd81c0420a4f7ce"
  
  # Specify a proposal by URL (snapshot.box)
  python enhanced_dao_vote_ripper.py --proposal "https://snapshot.box/#/s:leviathannews.eth/proposal/0xd4e8f403b577e3f56baea657e1a638cd0ba9f9d9df18a8d74e45b90c30d6578f"
  
  # Custom output filename
  python enhanced_dao_vote_ripper.py --output my_votes.csv
  
  # Custom output directory
  python enhanced_dao_vote_ripper.py --output /path/to/reports/
        """
    )
    
    parser.add_argument(
        '--proposal', '-p',
        action='append',
        help='Proposal ID or Snapshot URL to process. Can be specified multiple times for multiple proposals. '
             'If not specified, uses default proposal.'
    )
    
    parser.add_argument(
        '--output', '-o',
        help='Output filename or directory. If directory, creates timestamped filename. '
             'If not specified, creates timestamped filename in current directory.'
    )
    
    return parser.parse_args()

if __name__ == "__main__":
    args = parse_arguments()
    
    # Process proposals from command line arguments
    proposals = {}
    if args.proposal:
        for i, proposal_input in enumerate(args.proposal):
            proposal_id = extract_proposal_id(proposal_input)
            if proposal_id:
                proposal_name = f"proposal_{i+1}"
                proposals[proposal_name] = proposal_id
                print(f"Added proposal: {proposal_name} = {proposal_id}")
            else:
                print(f"Warning: Could not extract proposal ID from: {proposal_input}")
    else:
        # Use default proposals (override, don't append)
        proposals = DEFAULT_PROPOSALS
    
    if not proposals:
        print("Error: No valid proposals specified")
        sys.exit(1)
    
    main(proposals=proposals, output_path=args.output)
