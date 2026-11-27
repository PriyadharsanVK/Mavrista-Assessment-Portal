#!/usr/bin/env python3
"""Create a new administrator or reset an existing administrator's password."""
import argparse
import getpass
import re
import secrets
import sys

import server

def main():
    parser = argparse.ArgumentParser(description='Create or reset an assessment portal administrator account.')
    parser.add_argument('--email', help='Admin email address')
    parser.add_argument('--password', help='Admin password (at least 6 characters)')
    parser.add_argument('--name', default='Administrator', help='Admin display name')
    parser.add_argument('--reset', action='store_true', help='Force password reset if email already exists')
    args = parser.parse_args()

    email = (args.email or input('Admin email: ')).strip()
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        print('Error: Enter a valid email address.', file=sys.stderr)
        return 2

    name = (args.name if args.email else input('Admin name (default: Administrator): ')).strip() or 'Administrator'

    if args.password:
        password = args.password
    else:
        password = getpass.getpass('Password (at least 6 characters): ')
        confirm = getpass.getpass('Confirm password: ')
        if password != confirm:
            print('Error: Passwords do not match.', file=sys.stderr)
            return 2

    try:
        encoded = server.password_hash(password)
    except ValueError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 2

    server.init_db()
    con = server.db()

    existing = con.execute('SELECT id, role, name FROM users WHERE email=? COLLATE NOCASE', (email,)).fetchone()
    if existing:
        user_id = existing['id']
        con.execute(
            'UPDATE users SET password_hash=?, role="admin", name=?, status="Active" WHERE id=?',
            (encoded, name or existing['name'], user_id)
        )
        con.commit()
        print(f'Administrator password updated successfully for {email} (ID: {user_id})')
        return 0

    try:
        admin_id = 'ADM-' + secrets.token_hex(5)
        con.execute(
            'INSERT INTO users(id, role, name, email, password_hash, created_at) VALUES(?,?,?,?,?,?)',
            (admin_id, 'admin', name, email, encoded, server.stamp())
        )
        con.commit()
    except Exception as exc:
        print(f'Could not create administrator: {exc}', file=sys.stderr)
        return 1

    print(f'Administrator created successfully: {email} (ID: {admin_id})')
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
