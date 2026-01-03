"""
Gmail Maintenance Tool - Email Data Scraper

This script connects to Gmail API locally and scrapes email metadata:
- Sender
- Title (subject)
- Size (including attachments)
- Read status

Setup required:
1. Install dependencies: pip install -r requirements.txt
2. Create a Google Cloud Project and enable Gmail API
3. Create OAuth 2.0 credentials (Desktop app)
4. Download credentials.json and place in this directory
5. Run this script - it will open a browser for authentication on first run
6. Go to https://console.cloud.google.com/apis/api/gmail.googleapis.com/metrics?project=gmail-maintenance-483118
   and enable the Gmail API.

"""

import os
import pickle
import base64
import re
from email import message_from_bytes
from typing import List, Dict, Optional
import json

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Gmail API scopes - gmail.modify allows moving emails to trash
# This scope is sufficient for trash operations (not permanent delete)
SCOPES = ['https://www.googleapis.com/auth/gmail.modify']

# Token and credentials file paths
TOKEN_FILE = 'token.pickle'
CREDENTIALS_FILE = 'credentials.json'


def authenticate_gmail() -> Optional[Credentials]:
    """
    Authenticate and return Gmail API credentials.
    Handles OAuth flow for local execution.
    
    Returns:
        Credentials object if successful, None otherwise
    """
    creds = None
    
    # Check if we have a saved token
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, 'rb') as token:
            creds = pickle.load(token)
    
    # Check if credentials need to be refreshed or re-authenticated
    needs_reauth = False
    
    if not creds or not creds.valid:
        needs_reauth = True
    elif creds.expired and creds.refresh_token:
        # Try to refresh expired token
        try:
            creds.refresh(Request())
        except Exception:
            # Refresh failed, need to re-authenticate
            needs_reauth = True
    else:
        # Check if token has all required scopes
        # Note: Some credential objects may not have scopes attribute set
        token_scopes = getattr(creds, 'scopes', None)
        if token_scopes:
            missing_scopes = set(SCOPES) - set(token_scopes)
            if missing_scopes:
                print(f"\n⚠️  Token is missing required scopes: {missing_scopes}")
                print("Re-authenticating to get updated permissions...")
                needs_reauth = True
        else:
            # If scopes aren't set, we can't verify - be safe and re-authenticate
            # This handles cases where old tokens don't have scope info
            print("\n⚠️  Cannot verify token scopes. Re-authenticating to ensure proper permissions...")
            needs_reauth = True
    
    if needs_reauth:
        if not os.path.exists(CREDENTIALS_FILE):
            print(f"ERROR: {CREDENTIALS_FILE} not found!")
            print("\nSetup steps:")
            print("1. Go to https://console.cloud.google.com/")
            print("2. Create a new project or select existing one")
            print("3. Enable Gmail API")
            print("4. Go to 'Credentials' -> 'Create Credentials' -> 'OAuth 2.0 Client ID'")
            print("5. Choose 'Desktop app' as application type")
            print("6. Download the JSON file and save it as 'credentials.json' in this directory")
            return None
        
        # Delete old token file if it exists (to force fresh authentication)
        if os.path.exists(TOKEN_FILE):
            try:
                os.remove(TOKEN_FILE)
                print("Removed old token file to ensure fresh authentication with correct scopes.")
            except Exception as e:
                print(f"Warning: Could not remove old token file: {e}")
        
        print("\nA browser window will open for authentication.")
        print("Please grant ALL requested permissions (read and modify).")
        flow = InstalledAppFlow.from_client_secrets_file(
            CREDENTIALS_FILE, SCOPES)
        creds = flow.run_local_server(port=0)
        
        # Save the credentials for the next run
        with open(TOKEN_FILE, 'wb') as token:
            pickle.dump(creds, token)
        print("Authentication successful! Token saved for future use.")
    
    return creds


def get_message_size(service, user_id: str, message_id: str) -> int:
    """
    Get the total size of a message including all attachments.
    
    Args:
        service: Gmail API service object
        user_id: User's email address (usually 'me')
        message_id: ID of the message
        
    Returns:
        Total size in bytes
    """
    try:
        # Get message with full format to access sizeEstimate
        message = service.users().messages().get(
            userId=user_id, 
            id=message_id,
            format='full'
        ).execute()
        
        # Base message size estimate (in bytes)
        size = message.get('sizeEstimate', 0)
        
        # Check for attachments and add their sizes
        payload = message.get('payload', {})
        parts = payload.get('parts', [])
        
        if parts:
            for part in parts:
                # Check if this part has attachments
                if part.get('filename'):
                    attachment_id = part.get('body', {}).get('attachmentId')
                    if attachment_id:
                        attachment = service.users().messages().attachments().get(
                            userId=user_id,
                            messageId=message_id,
                            id=attachment_id
                        ).execute()
                        # Attachment size is in bytes
                        size += int(attachment.get('size', 0))
                
                # Recursively check nested parts (for multipart messages)
                nested_parts = part.get('parts', [])
                if nested_parts:
                    for nested_part in nested_parts:
                        if nested_part.get('filename'):
                            attachment_id = nested_part.get('body', {}).get('attachmentId')
                            if attachment_id:
                                attachment = service.users().messages().attachments().get(
                                    userId=user_id,
                                    messageId=message_id,
                                    id=attachment_id
                                ).execute()
                                size += int(attachment.get('size', 0))
        else:
            # Single part message - check if it has an attachment
            if payload.get('filename'):
                attachment_id = payload.get('body', {}).get('attachmentId')
                if attachment_id:
                    attachment = service.users().messages().attachments().get(
                        userId=user_id,
                        messageId=message_id,
                        id=attachment_id
                    ).execute()
                    size += int(attachment.get('size', 0))
        
        return size
    except HttpError as error:
        print(f"Error getting message size for {message_id}: {error}")
        return 0


def parse_email_headers(headers: List[Dict]) -> Dict[str, str]:
    """
    Parse email headers into a dictionary.
    
    Args:
        headers: List of header dictionaries from Gmail API
        
    Returns:
        Dictionary with header names as keys
    """
    parsed = {}
    for header in headers:
        name = header.get('name', '').lower()
        value = header.get('value', '')
        parsed[name] = value
    return parsed


def normalize_sender_email(sender_string: str) -> str:
    """
    Extract and normalize email address from sender string.
    Handles formats like:
    - "Name <email@example.com>"
    - "email@example.com"
    - "Name email@example.com"
    
    Args:
        sender_string: Full sender string from email header
        
    Returns:
        Normalized email address (lowercase)
    """
    if not sender_string:
        return 'unknown'
    
    # Try to extract email address using regex
    email_match = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', sender_string)
    if email_match:
        return email_match.group(0).lower()
    
    # If no email pattern found, return the string as-is (lowercase)
    return sender_string.lower()


def scrape_all_emails_from_sender(sender_email: str) -> List[Dict]:
    """
    Scrape ALL emails from a specific sender (no limit).
    
    Args:
        sender_email: Email address of the sender
        
    Returns:
        List of dictionaries containing email metadata
    """
    # Extract email address from sender string (handle "Name <email@example.com>" format)
    email_match = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', sender_email)
    if email_match:
        sender_address = email_match.group(0)
    else:
        sender_address = sender_email
    
    query = f'from:{sender_address}'
    print(f"\nDownloading ALL emails from: {sender_address}")
    print("This may take a while if there are many emails...")
    
    creds = authenticate_gmail()
    if not creds:
        print("Authentication failed. Please check your credentials.")
        return []
    
    try:
        service = build('gmail', 'v1', credentials=creds)
        
        # Get all messages with pagination
        all_messages = []
        page_token = None
        
        print("Fetching message list...")
        while True:
            results = service.users().messages().list(
                userId='me',
                maxResults=500,  # Gmail API limit is 500 per request
                q=query,
                pageToken=page_token
            ).execute()
            
            messages = results.get('messages', [])
            all_messages.extend(messages)
            
            print(f"Found {len(all_messages)} messages so far...")
            
            if 'nextPageToken' not in results:
                break
            page_token = results['nextPageToken']
        
        print(f"Total messages to process: {len(all_messages)}")
        
        emails = []
        total = len(all_messages)
        
        for idx, msg in enumerate(all_messages, 1):
            if idx % 50 == 0:
                print(f"Processing email {idx}/{total}...")
            
            try:
                # Get message details
                message = service.users().messages().get(
                    userId='me',
                    id=msg['id'],
                    format='metadata',
                    metadataHeaders=['From', 'Subject', 'Date']
                ).execute()
                
                # Parse headers
                headers = parse_email_headers(message.get('payload', {}).get('headers', []))
                
                # Get read status
                label_ids = message.get('labelIds', [])
                is_read = 'UNREAD' not in label_ids
                
                # Get size (including attachments)
                size_bytes = get_message_size(service, 'me', msg['id'])
                
                email_data = {
                    'id': msg['id'],
                    'sender': headers.get('from', 'Unknown'),
                    'subject': headers.get('subject', '(No Subject)'),
                    'date': headers.get('date', ''),
                    'size_bytes': size_bytes,
                    'size_mb': round(size_bytes / (1024 * 1024), 2),
                    'is_read': is_read,
                    'thread_id': message.get('threadId', ''),
                    'snippet': message.get('snippet', '')
                }
                
                emails.append(email_data)
                
            except HttpError as error:
                print(f"Error processing message {msg['id']}: {error}")
                continue
        
        print(f"\nSuccessfully scraped {len(emails)} emails from {sender_address}")
        return emails
        
    except HttpError as error:
        print(f"An error occurred: {error}")
        return []


def scrape_emails(max_results: int = 500, query: str = '') -> List[Dict]:
    """
    Scrape email metadata from Gmail.
    
    Args:
        max_results: Maximum number of emails to retrieve (default: 500)
        query: Gmail search query (e.g., 'from:example@gmail.com', 'is:unread')
        
    Returns:
        List of dictionaries containing email metadata
    """
    creds = authenticate_gmail()
    if not creds:
        print("Authentication failed. Please check your credentials.")
        return []
    
    try:
        service = build('gmail', 'v1', credentials=creds)
        
        # List messages
        print(f"Fetching emails (max: {max_results})...")
        if query:
            print(f"Using query: {query}")
        
        results = service.users().messages().list(
            userId='me',
            maxResults=min(max_results, 500),  # Gmail API limit is 500 per request
            q=query
        ).execute()
        
        messages = results.get('messages', [])
        print(f"Found {len(messages)} messages")
        
        # If we need more than 500, paginate
        while len(messages) < max_results and 'nextPageToken' in results:
            results = service.users().messages().list(
                userId='me',
                maxResults=min(max_results - len(messages), 500),
                q=query,
                pageToken=results['nextPageToken']
            ).execute()
            messages.extend(results.get('messages', []))
        
        emails = []
        total = len(messages)
        
        for idx, msg in enumerate(messages, 1):
            if idx % 50 == 0:
                print(f"Processing email {idx}/{total}...")
            
            try:
                # Get message details
                message = service.users().messages().get(
                    userId='me',
                    id=msg['id'],
                    format='metadata',
                    metadataHeaders=['From', 'Subject', 'Date']
                ).execute()
                
                # Parse headers
                headers = parse_email_headers(message.get('payload', {}).get('headers', []))
                
                # Get read status
                label_ids = message.get('labelIds', [])
                is_read = 'UNREAD' not in label_ids
                
                # Get size (including attachments)
                size_bytes = get_message_size(service, 'me', msg['id'])
                
                email_data = {
                    'id': msg['id'],
                    'sender': headers.get('from', 'Unknown'),
                    'subject': headers.get('subject', '(No Subject)'),
                    'date': headers.get('date', ''),
                    'size_bytes': size_bytes,
                    'size_mb': round(size_bytes / (1024 * 1024), 2),
                    'is_read': is_read,
                    'thread_id': message.get('threadId', ''),
                    'snippet': message.get('snippet', '')
                }
                
                emails.append(email_data)
                
            except HttpError as error:
                print(f"Error processing message {msg['id']}: {error}")
                continue
        
        print(f"\nSuccessfully scraped {len(emails)} emails")
        return emails
        
    except HttpError as error:
        print(f"An error occurred: {error}")
        return []


def load_from_json(filename: str = 'gmail_data.json') -> List[Dict]:
    """
    Load email data from JSON file.
    
    Args:
        filename: Input filename
        
    Returns:
        List of email dictionaries, or empty list if file doesn't exist
    """
    if not os.path.exists(filename):
        return []
    
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            emails = json.load(f)
        print(f"Loaded {len(emails)} emails from {filename}")
        return emails
    except (json.JSONDecodeError, IOError) as e:
        print(f"Error loading {filename}: {e}")
        return []


def load_all_sender_data(sender_dir: str = 'sender_data') -> List[Dict]:
    """
    Load all email data from JSON files in the sender_data directory.
    
    Args:
        sender_dir: Directory containing sender-specific JSON files
        
    Returns:
        List of all email dictionaries from all sender files
    """
    all_emails = []
    
    if not os.path.exists(sender_dir):
        return all_emails
    
    json_files = [f for f in os.listdir(sender_dir) if f.endswith('.json')]
    
    if not json_files:
        return all_emails
    
    print(f"\nLoading emails from {len(json_files)} sender data file(s)...")
    
    for json_file in json_files:
        filepath = os.path.join(sender_dir, json_file)
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                emails = json.load(f)
                all_emails.extend(emails)
                print(f"  Loaded {len(emails)} emails from {json_file}")
        except (json.JSONDecodeError, IOError) as e:
            print(f"  Error loading {json_file}: {e}")
            continue
    
    print(f"Total emails loaded from sender_data: {len(all_emails)}")
    return all_emails


def merge_email_data(main_emails: List[Dict], sender_emails: List[Dict]) -> List[Dict]:
    """
    Merge email data from main dataset and sender-specific datasets.
    Deduplicates by email ID to avoid counting the same email twice.
    
    Args:
        main_emails: Emails from main gmail_data.json
        sender_emails: Emails from sender_data/ folder
        
    Returns:
        Merged list of unique emails (by ID)
    """
    # Use a dictionary to deduplicate by email ID
    email_dict = {}
    
    # Add main emails first
    for email in main_emails:
        email_id = email.get('id')
        if email_id:
            email_dict[email_id] = email
    
    # Add sender emails (will overwrite if duplicate, but that's fine)
    for email in sender_emails:
        email_id = email.get('id')
        if email_id:
            email_dict[email_id] = email
    
    merged = list(email_dict.values())
    
    if sender_emails:
        duplicates = len(main_emails) + len(sender_emails) - len(merged)
        if duplicates > 0:
            print(f"Note: {duplicates} duplicate email(s) removed from merge")
    
    return merged


def get_sender_filename(sender_email: str, sender_dir: str = 'sender_data') -> str:
    """
    Generate a safe filename for a sender email.
    Normalizes the email address first to ensure consistent filenames.
    
    Args:
        sender_email: Email address of the sender (will be normalized)
        sender_dir: Directory for sender data files
        
    Returns:
        Full file path for the sender's data file
    """
    # Normalize email address first
    normalized_email = normalize_sender_email(sender_email)
    
    # Create safe filename from normalized email
    safe_sender = re.sub(r'[<>:"/\\|?*]', '_', normalized_email)
    safe_sender = safe_sender.replace('@', '_at_')
    safe_sender = safe_sender[:100]  # Limit filename length
    return os.path.join(sender_dir, f"{safe_sender}.json")


def sender_already_downloaded(sender_email: str, sender_dir: str = 'sender_data') -> bool:
    """
    Check if a sender's emails have already been downloaded.
    
    Args:
        sender_email: Email address of the sender
        sender_dir: Directory containing sender data files
        
    Returns:
        True if sender data file exists, False otherwise
    """
    filename = get_sender_filename(sender_email, sender_dir)
    return os.path.exists(filename)


def download_sender_emails(sender_email: str, sender_stats: Dict, sender_dir: str = 'sender_data') -> bool:
    """
    Download all emails from a sender and save to file.
    
    Args:
        sender_email: Email address of the sender
        sender_stats: Statistics dictionary for the sender
        sender_dir: Directory to save sender data files
        
    Returns:
        True if successful, False otherwise
    """
    print(f"\nDownloading ALL emails from: {sender_email}")
    print(f"Unread emails in current dataset: {sender_stats['count']}")
    print("This may take a while...")
    
    # Download all emails from this sender
    sender_emails = scrape_all_emails_from_sender(sender_email)
    
    if sender_emails:
        # Get filename and save
        sender_filename = get_sender_filename(sender_email, sender_dir)
        save_to_json(sender_emails, sender_filename)
        
        # Print summary of downloaded emails
        sender_total_size = sum(e['size_bytes'] for e in sender_emails)
        sender_read_count = sum(1 for e in sender_emails if e['is_read'])
        sender_unread_count = len(sender_emails) - sender_read_count
        
        print("\n" + "="*60)
        print(f"SENDER EMAIL SUMMARY: {sender_email}")
        print("="*60)
        print(f"Total emails: {len(sender_emails)}")
        print(f"Read: {sender_read_count} ({sender_read_count/len(sender_emails)*100:.1f}%)")
        print(f"Unread: {sender_unread_count} ({sender_unread_count/len(sender_emails)*100:.1f}%)")
        print(f"Total size: {sender_total_size / (1024**3):.2f} GB ({sender_total_size / (1024**2):.2f} MB)")
        print("="*60)
        return True
    else:
        print(f"No emails were retrieved from {sender_email}.")
        return False


def count_emails_from_sender(sender_email: str) -> int:
    """
    Count total number of emails from a sender (for preview before deletion).
    
    Args:
        sender_email: Email address of the sender
        
    Returns:
        Total count of emails from this sender
    """
    # Extract email address from sender string
    email_match = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', sender_email)
    if email_match:
        sender_address = email_match.group(0)
    else:
        sender_address = sender_email
    
    query = f'from:{sender_address}'
    
    creds = authenticate_gmail()
    if not creds:
        return 0
    
    try:
        service = build('gmail', 'v1', credentials=creds)
        
        # Count all messages with pagination
        total_count = 0
        page_token = None
        
        while True:
            results = service.users().messages().list(
                userId='me',
                maxResults=500,
                q=query,
                pageToken=page_token
            ).execute()
            
            messages = results.get('messages', [])
            total_count += len(messages)
            
            if 'nextPageToken' not in results:
                break
            page_token = results['nextPageToken']
        
        return total_count
        
    except HttpError as error:
        print(f"Error counting emails: {error}")
        return 0


def delete_all_emails_from_sender(sender_email: str) -> tuple[int, int]:
    """
    Move ALL emails from a specific sender to Trash using Gmail API query.
    Uses batch trash for efficiency (emails can be recovered from Trash for 30 days).
    
    Args:
        sender_email: Email address of the sender
        
    Returns:
        Tuple of (successful_trashed, failed_trashed)
    """
    # Extract email address from sender string
    email_match = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', sender_email)
    if email_match:
        sender_address = email_match.group(0)
    else:
        sender_address = sender_email
    
    query = f'from:{sender_address}'
    
    creds = authenticate_gmail()
    if not creds:
        print("Authentication failed. Please check your credentials.")
        return (0, 0)
    
    try:
        service = build('gmail', 'v1', credentials=creds)
        
        # Get all message IDs with pagination
        all_message_ids = []
        page_token = None
        
        print("Collecting email IDs to move to Trash...")
        while True:
            results = service.users().messages().list(
                userId='me',
                maxResults=500,
                q=query,
                pageToken=page_token
            ).execute()
            
            messages = results.get('messages', [])
            message_ids = [msg['id'] for msg in messages]
            all_message_ids.extend(message_ids)
            
            print(f"Found {len(all_message_ids)} emails so far...")
            
            if 'nextPageToken' not in results:
                break
            page_token = results['nextPageToken']
        
        if not all_message_ids:
            print("No emails found to move to Trash.")
            return (0, 0)
        
        print(f"Total emails to move to Trash: {len(all_message_ids)}")
        
        # Gmail API doesn't have batchTrash, so we'll use individual trash calls
        # But we can process them efficiently
        successful = 0
        failed = 0
        
        # Process in batches for efficiency (though each call is individual)
        batch_size = 100  # Process 100 at a time for progress reporting
        total_batches = (len(all_message_ids) + batch_size - 1) // batch_size
        
        for i in range(0, len(all_message_ids), batch_size):
            batch = all_message_ids[i:i + batch_size]
            batch_num = (i // batch_size) + 1
            
            print(f"Moving batch {batch_num}/{total_batches} to Trash ({len(batch)} emails)...")
            
            for msg_id in batch:
                try:
                    service.users().messages().trash(
                        userId='me',
                        id=msg_id
                    ).execute()
                    successful += 1
                except HttpError as error:
                    print(f"  Error moving message {msg_id} to Trash: {error}")
                    failed += 1
            
            if batch_num % 10 == 0 or batch_num == total_batches:
                print(f"  Progress: {successful} moved to Trash, {failed} failed")
        
        return (successful, failed)
        
    except HttpError as error:
        print(f"An error occurred: {error}")
        return (0, len(all_message_ids) if 'all_message_ids' in locals() else 0)


def download_all_top_senders(sorted_senders: List[tuple], top_n: int = 20, sender_dir: str = 'sender_data') -> None:
    """
    Download all emails from top senders that haven't been downloaded yet.
    
    Args:
        sorted_senders: List of (sender_email, stats_dict) tuples sorted by size
        top_n: Number of top senders to process
        sender_dir: Directory for sender data files
    """
    # Get top N senders
    top_senders = sorted_senders[:top_n]
    
    # Check which senders already have files
    already_downloaded = []
    need_download = []
    
    for sender_email, sender_stats in top_senders:
        if sender_already_downloaded(sender_email, sender_dir):
            already_downloaded.append((sender_email, sender_stats))
        else:
            need_download.append((sender_email, sender_stats))
    
    if not need_download:
        print(f"\nAll top {top_n} senders have already been downloaded!")
        if already_downloaded:
            print(f"Senders already downloaded: {len(already_downloaded)}")
        return
    
    print("\n" + "="*80)
    print("DOWNLOADING ALL TOP SENDERS")
    print("="*80)
    print(f"Total top senders: {len(top_senders)}")
    print(f"Already downloaded: {len(already_downloaded)}")
    print(f"Need to download: {len(need_download)}")
    print("="*80)
    
    if already_downloaded:
        print("\nSenders already downloaded (skipping):")
        for sender_email, _ in already_downloaded:
            print(f"  - {sender_email}")
    
    print(f"\nDownloading {len(need_download)} sender(s)...")
    print("(This may take a very long time depending on the number of emails)")
    
    successful = 0
    failed = 0
    
    for idx, (sender_email, sender_stats) in enumerate(need_download, 1):
        print(f"\n[{idx}/{len(need_download)}] Processing: {sender_email}")
        
        try:
            if download_sender_emails(sender_email, sender_stats, sender_dir):
                successful += 1
            else:
                failed += 1
        except KeyboardInterrupt:
            print("\n\nDownload cancelled by user.")
            print(f"Successfully downloaded: {successful}")
            print(f"Failed: {failed}")
            print(f"Remaining: {len(need_download) - idx}")
            return
        except Exception as e:
            print(f"Error downloading {sender_email}: {e}")
            failed += 1
    
    print("\n" + "="*80)
    print("DOWNLOAD SUMMARY")
    print("="*80)
    print(f"Successfully downloaded: {successful}")
    print(f"Failed: {failed}")
    print(f"Already had data: {len(already_downloaded)}")
    print("="*80)


def save_to_json(emails: List[Dict], filename: str = 'gmail_data.json'):
    """
    Save email data to JSON file.
    
    Args:
        emails: List of email dictionaries
        filename: Output filename (can include subdirectory path)
    """
    # Create directory if it doesn't exist
    dir_path = os.path.dirname(filename)
    if dir_path and not os.path.exists(dir_path):
        os.makedirs(dir_path)
        print(f"Created directory: {dir_path}")
    
    with open(filename, 'w', encoding='utf-8') as f:
        json.dump(emails, f, indent=2, ensure_ascii=False)
    print(f"Data saved to {filename}")


def print_summary(emails: List[Dict]):
    """
    Print a summary of scraped email data.
    
    Args:
        emails: List of email dictionaries
    """
    if not emails:
        print("No emails to summarize.")
        return
    
    total_size = sum(e['size_bytes'] for e in emails)
    read_count = sum(1 for e in emails if e['is_read'])
    unread_count = len(emails) - read_count
    
    print("\n" + "="*60)
    print("EMAIL SUMMARY")
    print("="*60)
    print(f"Total emails: {len(emails)}")
    print(f"Read: {read_count} ({read_count/len(emails)*100:.1f}%)")
    print(f"Unread: {unread_count} ({unread_count/len(emails)*100:.1f}%)")
    print(f"Total size: {total_size / (1024**3):.2f} GB ({total_size / (1024**2):.2f} MB)")
    print(f"Average size per email: {total_size / len(emails) / (1024**2):.2f} MB")
    print("="*60)


def analyze_top_unread_senders(emails: List[Dict], top_n: int = 20) -> List[tuple]:
    """
    Analyze and report top senders with most unread emails, measured by total email size.
    
    Args:
        emails: List of email dictionaries
        top_n: Number of top senders to display (default: 20)
        
    Returns:
        List of tuples (sender_email, stats_dict) sorted by total size (descending)
    """
    if not emails:
        print("No emails to analyze.")
        return []
    
    # Filter unread emails
    unread_emails = [e for e in emails if not e['is_read']]
    
    if not unread_emails:
        print("\nNo unread emails found.")
        return []
    
    # Group by normalized email address (not display name)
    # This ensures senders with same email but different names are grouped together
    sender_stats = {}
    sender_display_names = {}  # Track most common display name for each email
    
    for email in unread_emails:
        sender_string = email['sender']
        normalized_email = normalize_sender_email(sender_string)
        size_bytes = email['size_bytes']
        
        if normalized_email not in sender_stats:
            sender_stats[normalized_email] = {
                'total_size_bytes': 0,
                'count': 0,
                'emails': [],
                'display_names': {}  # Track all display names seen
            }
            sender_display_names[normalized_email] = sender_string
        
        sender_stats[normalized_email]['total_size_bytes'] += size_bytes
        sender_stats[normalized_email]['count'] += 1
        sender_stats[normalized_email]['emails'].append(email)
        
        # Track display names to show the most common one
        if sender_string != normalized_email:
            if sender_string not in sender_stats[normalized_email]['display_names']:
                sender_stats[normalized_email]['display_names'][sender_string] = 0
            sender_stats[normalized_email]['display_names'][sender_string] += 1
            
            # Update display name if this one is more common
            most_common = max(
                sender_stats[normalized_email]['display_names'].items(),
                key=lambda x: x[1]
            )[0]
            sender_display_names[normalized_email] = most_common
    
    # Sort by total size (descending)
    sorted_senders = sorted(
        sender_stats.items(),
        key=lambda x: x[1]['total_size_bytes'],
        reverse=True
    )
    
    # Print report
    print("\n" + "="*80)
    print(f"TOP {min(top_n, len(sorted_senders))} SENDERS BY UNREAD EMAIL SIZE")
    print("="*80)
    print(f"{'Rank':<6} {'Sender':<50} {'Total Size':<15} {'Count':<8}")
    print("-"*80)
    
    total_unread_size = sum(e['size_bytes'] for e in unread_emails)
    
    for rank, (normalized_email, stats) in enumerate(sorted_senders[:top_n], 1):
        size_mb = stats['total_size_bytes'] / (1024**2)
        size_gb = stats['total_size_bytes'] / (1024**3)
        
        # Use the most common display name, or the email if no display name
        display_name = sender_display_names.get(normalized_email, normalized_email)
        
        # Truncate sender if too long
        display_sender = display_name[:47] + "..." if len(display_name) > 50 else display_name
        
        if size_gb >= 1.0:
            size_str = f"{size_gb:.2f} GB"
        else:
            size_str = f"{size_mb:.2f} MB"
        
        print(f"{rank:<6} {display_sender:<50} {size_str:<15} {stats['count']:<8}")
    
    print("-"*80)
    print(f"\nTotal unread emails: {len(unread_emails)}")
    print(f"Total unread size: {total_unread_size / (1024**3):.2f} GB ({total_unread_size / (1024**2):.2f} MB)")
    print("="*80)
    
    return sorted_senders


if __name__ == '__main__':
    print("Gmail Maintenance Tool - Email Data Scraper")
    print("="*60)
    
    DATA_FILE = 'gmail_data.json'
    emails = []
    
    # Check if existing data exists
    if os.path.exists(DATA_FILE):
        print(f"\nFound existing data file: {DATA_FILE}")
        while True:
            response = input("Do you want to download email header information again? (y/n): ").strip().lower()
            if response in ['y', 'yes']:
                # Scrape emails (modify max_results and query as needed)
                # Example queries:
                #   '' - all emails
                #   'is:unread' - unread emails only
                #   'from:example@gmail.com' - emails from specific sender
                #   'older_than:1y' - emails older than 1 year
                
                emails = scrape_emails(max_results=500, query='')
                
                if emails:
                    # Save to JSON
                    save_to_json(emails)
                else:
                    print("No emails were retrieved. Check your authentication and try again.")
                    break
                break
            elif response in ['n', 'no']:
                # Load existing data
                emails = load_from_json(DATA_FILE)
                if not emails:
                    print("Could not load existing data. Exiting.")
                    break
                break
            else:
                print("Please enter 'y' or 'n'")
    else:
        # No existing data, scrape emails
        print(f"\nNo existing data file found. Downloading email header information...")
        # Scrape emails (modify max_results and query as needed)
        # Example queries:
        #   '' - all emails
        #   'is:unread' - unread emails only
        #   'from:example@gmail.com' - emails from specific sender
        #   'older_than:1y' - emails older than 1 year
        
        emails = scrape_emails(max_results=500, query='')
        
        if emails:
            # Save to JSON
            save_to_json(emails)
        else:
            print("No emails were retrieved. Check your authentication and try again.")
    
    # Analyze emails if we have data
    if emails:
        # Load additional emails from sender_data folder
        sender_emails = load_all_sender_data('sender_data')
        
        # Merge main emails with sender-specific emails
        if sender_emails:
            print("\nMerging main dataset with sender-specific data...")
            all_emails = merge_email_data(emails, sender_emails)
            print(f"Total emails for analysis: {len(all_emails)} (main: {len(emails)}, sender_data: {len(sender_emails)})")
        else:
            all_emails = emails
        
        # Print summary (using merged data)
        print_summary(all_emails)
        
        # Analyze top unread senders (using merged data)
        sorted_senders = analyze_top_unread_senders(all_emails, top_n=20)
        
        # Prompt for download/delete options
        if sorted_senders:
            print("\n" + "="*80)
            print("DOWNLOAD / DELETE OPTIONS")
            print("="*80)
            print("1. Download all emails from a specific sender (enter rank number)")
            print("2. Download all emails from all top senders (enter 'all')")
            print("3. Delete all emails from sender(s) (enter 'delete <rank>' or 'delete <rank1> <rank2> ...')")
            print("4. Skip (enter 0 or press Enter)")
            print("="*80)
            
            while True:
                try:
                    choice = input("\nEnter your choice: ").strip().lower()
                    
                    if not choice or choice == '0':
                        print("Skipping.")
                        break
                    
                    # Option 2: Download all top senders
                    if choice == 'all':
                        print("\nThis will download all emails from all top senders that haven't been downloaded yet.")
                        confirm = input("Continue? (y/n): ").strip().lower()
                        if confirm in ['y', 'yes']:
                            download_all_top_senders(sorted_senders, top_n=20)
                        else:
                            print("Cancelled.")
                        break
                    
                    # Option 3: Delete all emails from sender(s)
                    if choice.startswith('delete '):
                        try:
                            rank_str = choice.replace('delete ', '').strip()
                            
                            # Parse multiple ranks (support both space-separated and comma-separated)
                            rank_str = rank_str.replace(',', ' ')
                            rank_parts = rank_str.split()
                            
                            if not rank_parts:
                                print("No ranks specified. Use 'delete <rank>' or 'delete <rank1> <rank2> ...'")
                                continue
                            
                            # Parse and validate ranks
                            ranks = []
                            for part in rank_parts:
                                try:
                                    rank = int(part)
                                    if rank < 1 or rank > len(sorted_senders):
                                        print(f"Rank {rank} is out of range (1-{len(sorted_senders)})")
                                        break
                                    if rank in ranks:
                                        print(f"Rank {rank} specified multiple times, ignoring duplicate.")
                                        continue
                                    ranks.append(rank)
                                except ValueError:
                                    print(f"'{part}' is not a valid rank number.")
                                    break
                            else:
                                # All ranks parsed successfully
                                if not ranks:
                                    continue
                                
                                # Get sender info for all ranks
                                senders_to_delete = []
                                total_email_count = 0
                                
                                print("\nCounting emails from selected senders...")
                                for rank in sorted(ranks):  # Sort for consistent display
                                    sender_email, sender_stats = sorted_senders[rank - 1]
                                    email_count = count_emails_from_sender(sender_email)
                                    senders_to_delete.append({
                                        'rank': rank,
                                        'email': sender_email,
                                        'stats': sender_stats,
                                        'count': email_count
                                    })
                                    total_email_count += email_count
                                
                                if total_email_count == 0:
                                    print("No emails found from the selected senders.")
                                    break
                                
                                # Show warning and get confirmation
                                print("\n" + "="*80)
                                print("⚠️  WARNING: MOVING EMAILS TO TRASH ⚠️")
                                print("="*80)
                                print(f"Number of senders: {len(senders_to_delete)}")
                                print(f"Total emails to move to Trash: {total_email_count}")
                                print("\nSenders to process:")
                                for item in senders_to_delete:
                                    print(f"  Rank {item['rank']}: {item['email']} ({item['count']} emails)")
                                print("\nThis will move ALL emails from these senders to Trash.")
                                print("Emails can be recovered from Trash for 30 days.")
                                print("Emails will be moved to Trash from ALL folders (Inbox, Archive, etc.)")
                                print("="*80)
                                
                                confirm1 = input("\nType 'DELETE' to confirm: ").strip()
                                if confirm1 != 'DELETE':
                                    print("Deletion cancelled.")
                                    break
                                
                                confirm2 = input("Are you absolutely sure? Type 'YES' to proceed: ").strip()
                                if confirm2 != 'YES':
                                    print("Deletion cancelled.")
                                    break
                                
                                # Proceed with moving emails to Trash for all senders
                                print(f"\nMoving emails to Trash from {len(senders_to_delete)} sender(s)...")
                                total_successful = 0
                                total_failed = 0
                                
                                for idx, item in enumerate(senders_to_delete, 1):
                                    sender_email = item['email']
                                    email_count = item['count']
                                    
                                    print(f"\n[{idx}/{len(senders_to_delete)}] Moving {email_count} emails to Trash from: {sender_email}")
                                    successful, failed = delete_all_emails_from_sender(sender_email)
                                    total_successful += successful
                                    total_failed += failed
                                
                                # Final summary
                                print("\n" + "="*80)
                                print("TRASH SUMMARY")
                                print("="*80)
                                print(f"Senders processed: {len(senders_to_delete)}")
                                print(f"Total emails successfully moved to Trash: {total_successful}")
                                if total_failed > 0:
                                    print(f"Total emails failed to move: {total_failed}")
                                print("="*80)
                                
                                if total_successful > 0:
                                    print("\nNote: Emails have been moved to Trash and can be recovered")
                                    print("for 30 days from Gmail's Trash folder.")
                                
                                break
                            
                        except Exception as e:
                            print(f"Error processing delete command: {e}")
                            print("Format: 'delete <rank>' or 'delete <rank1> <rank2> ...' (e.g., 'delete 1 3 5')")
                            continue
                    
                    # Option 1: Download specific sender by rank
                    try:
                        rank = int(choice)
                        
                        if rank < 1 or rank > len(sorted_senders):
                            print(f"Please enter a rank between 1 and {len(sorted_senders)}, 'all', 'delete <rank>', or 0 to skip")
                            continue
                        
                        # Get sender email from rank (rank is 1-indexed, list is 0-indexed)
                        sender_email, sender_stats = sorted_senders[rank - 1]
                        
                        # Check if already downloaded
                        if sender_already_downloaded(sender_email):
                            print(f"\n{sender_email} has already been downloaded.")
                            overwrite = input("Download again anyway? (y/n): ").strip().lower()
                            if overwrite not in ['y', 'yes']:
                                print("Skipping.")
                                break
                        
                        # Download the sender
                        download_sender_emails(sender_email, sender_stats)
                        break
                        
                    except ValueError:
                        print(f"Please enter a rank number (1-{len(sorted_senders)}), 'all', 'delete <rank>', or 0 to skip")
                        continue
                    
                except KeyboardInterrupt:
                    print("\n\nOperation cancelled.")
                    break
        
        print("\nNext steps:")
        print("- Review gmail_data.json for detailed email information")
        print("- Review sender_data/ folder for individual sender data")
        print("- Use this data to identify emails for deletion")

