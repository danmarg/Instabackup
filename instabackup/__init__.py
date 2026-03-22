import argparse
import json
import os
import os.path
import re

from retry import retry
from pyinstapaper import instapaper
instapaper.REQUEST_DELAY_SECS = 0
from pyinstapaper.instapaper import Instapaper

def slugify(value):
    return re.sub(r'[^\w\- ]', '', value).strip()

@retry(delay=1, backoff=2, tries=3)
def get_text(bookmark):
    return bookmark.get_text()['data']

def main():
    parser = argparse.ArgumentParser(description = 'Backup Instapaper')
    parser.add_argument('--username', type=str, help='Instapaper username')
    parser.add_argument('--password', type=str, help='Instapaper password')
    parser.add_argument('--backup', type=str, help='Backup directory')
    parser.add_argument('--client_id', type=str, help='Instapaper OAuth client ID')
    parser.add_argument('--client_secret', type=str, help='Instapaper OAuth client secret')
    args = parser.parse_args()

    instapaper = Instapaper(args.client_id, args.client_secret)
    instapaper.login(args.username, args.password)

    # Load the backup index.
    INDEX_FILE = os.path.join(args.backup, '.index')
    index = {'bookmarks': {}, 'folders': {}}
    if os.path.exists(INDEX_FILE):
        with open(INDEX_FILE, 'r') as index_file:
            old_index = json.load(index_file)
            if 'bookmarks' in old_index and 'folders' in old_index:
                index = old_index
            else:
                # Migration for old index format.
                for k, v in old_index.items():
                    if isinstance(v, list):
                        index['folders'][k] = v
                    else:
                        index['bookmarks'][k] = v

    folders = instapaper.get_folders()

    folders = [(folder.folder_id, folder.title) for folder in folders] + [
               ('unread', 'unread'), ('archive', 'archive')]

    # Step 1: Fetch all changes from all folders.
    folder_data = {}
    for (fid, ftitle) in folders:
        print(f'Syncing "{ftitle}"')
        out = os.path.join(args.backup, ftitle)
        if not os.path.exists(out):
            os.makedirs(out)
        bs = []
        dels = []
        # instapaper.get_bookmarks_with_deleted only returns up to 500 bookmarks
        # at once. We use the 'have' parameter to paginate, adding the bookmarks
        # we've already seen to it.
        original_have = list(index['folders'].get(str(fid), []))
        have = list(original_have)
        while True:
            @retry(delay=1, backoff=2, tries=3)
            def fetch_bookmarks():
                return instapaper.get_bookmarks_with_deleted(
                        fid, limit=500, have=have)

            p_bs, p_dels = fetch_bookmarks()
            bs.extend(p_bs)
            dels.extend(str(d) for d in p_dels)
            if len(p_bs) < 500:
                break
            have.extend([str(b.bookmark_id) + ':' + b.hash for b in p_bs])
        folder_data[fid] = {'bs': bs, 'dels': dels, 'original_have': original_have, 'out': out}

    # Step 2: Process downloads and moves.
    # Collect all items that were moved (present in any folder's 'bs' and already in index).
    moved_ids = set()
    for data in folder_data.values():
        for b in data['bs']:
            if str(b.bookmark_id) in index['bookmarks']:
                moved_ids.add(str(b.bookmark_id))

    for (fid, ftitle) in folders:
        data = folder_data.get(fid)
        if not data:
            continue
        bs = data['bs']
        out = data['out']
        i = 0
        tot = len(bs)
        for b in bs:
            i += 1
            fname = os.path.join(out, slugify(b.title))
            if os.path.exists(fname + '.html'):
                fname += b.hash
            fname += '.html'
            key = str(b.bookmark_id)
            # If there was an older copy of this article somewhere else, just
            # move it.
            success = False
            if key in index['bookmarks']:
                print(f'\t[{i} of {tot}] - Moving existing "{b.title}"')
                try:
                    os.rename(index['bookmarks'][key], fname)
                    success = True
                except FileNotFoundError:
                    print('\t\tFile not found - trying to download instead')
                    index['bookmarks'].pop(key)
            # Otherwise, download the full text.
            if not success:
                print(f'\t[{i} of {tot}] - Downloading "{b.title}"')
                text = None
                try:
                    text = get_text(b)
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    print(f'Error downloading "{b.title}": {e}')
                    continue
                with open(fname, 'wb') as output:
                    output.write(text)
            # Save in the index the location of this item.
            index['bookmarks'][key] = fname

    # Step 3: Update folder bookmark lists and collect all active IDs.
    all_active_ids = set()

    for (fid, ftitle) in folders:
        data = folder_data.get(fid)
        if not data:
            continue
        dels_set = set(data['dels'])
        # A bookmark is removed from a folder if it's in its 'dels'
        # OR if it's in moved_ids (because if it's in 'bs' for this folder, it'll
        # be added back; if it's in 'bs' for ANOTHER folder, it should be removed from here).
        folder_bookmarks = {f for f in data['original_have'] if f.split(':')[0] not in dels_set and f.split(':')[0] not in moved_ids}
        for b in data['bs']:
            folder_bookmarks.add(str(b.bookmark_id) + ':' + b.hash)
        index['folders'][str(fid)] = list(folder_bookmarks)
        all_active_ids.update(f.split(':')[0] for f in folder_bookmarks)

    # Step 4: Remove bookmarks that are no longer in any folder.
    to_delete = [k for k in list(index['bookmarks'].keys()) if k not in all_active_ids]
    for key in to_delete:
        fname = index['bookmarks'][key]
        print(f'\tRemoving {fname}')
        try:
            os.remove(fname)
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f'Error removing file {fname}: {e}')
            continue
        index['bookmarks'].pop(key)

    # Step 5: Save the index.
    with open(INDEX_FILE + '.tmp', 'w') as index_file:
        json.dump(index, index_file)
    os.rename(INDEX_FILE + '.tmp', INDEX_FILE)
