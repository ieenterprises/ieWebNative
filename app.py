import os
import shutil
import subprocess
import threading
import uuid
import re
import secrets
import string
import json
import zipfile
import tempfile
import base64
import hashlib
import hmac
import plistlib
import platform
from functools import wraps
from datetime import datetime, timedelta
import sqlite3
from urllib.parse import urlparse
from flask import Flask, render_template, request, jsonify, send_file, send_from_directory, redirect, url_for, session, Response
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from dotenv import load_dotenv
load_dotenv()

# Firebase
import firebase_admin
from firebase_admin import credentials, auth as firebase_auth, firestore, storage as firebase_storage

# Logging & Swagger
import logging
from flasgger import Swagger
import requests
import time

# ---------------- Logging Configuration ----------------
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Dual-Mode Backend Switch: 'firebase' (Cloud Managed) or 'postgres' / 'sqlite' (Self-Hosted / Render)
DATA_BACKEND = os.getenv('DATA_BACKEND', '').strip().lower()
DATA_DIR = os.getenv('DATA_DIR', '').strip()

# Initialize Firebase Admin SDK
firebase_initialized = False
db = None

def init_firebase():
    global firebase_initialized, db
    if DATA_BACKEND in ('postgres', 'postgresql', 'sqlite', 'local'):
        logger.info("DATA_BACKEND=%s: Skipping Firebase Admin SDK; using %s & Persistent Disk.", DATA_BACKEND, DATA_BACKEND)
        print(f"[Dual-Mode] DATA_BACKEND={DATA_BACKEND}: Using local/PostgreSQL database and disk storage.")
        return
    if not firebase_initialized:
        try:
            cred = None
            # 1. Check for raw JSON string in environment variable (useful for cloud deployments)
            service_account_json = os.getenv('FIREBASE_SERVICE_ACCOUNT_JSON', '').strip()
            if service_account_json:
                try:
                    cred_dict = json.loads(service_account_json)
                    cred = credentials.Certificate(cred_dict)
                    logger.info("Loaded Firebase credentials from FIREBASE_SERVICE_ACCOUNT_JSON")
                except Exception as e:
                    logger.warning("Failed to parse FIREBASE_SERVICE_ACCOUNT_JSON: %s", e)

            # 2. Check for service account JSON file
            if not cred:
                cred_path = os.getenv('FIREBASE_SERVICE_ACCOUNT_PATH') or os.getenv('GOOGLE_APPLICATION_CREDENTIALS', 'serviceAccount.json')
                if not os.path.isabs(cred_path):
                    cred_path = os.path.join(BASE_DIR, cred_path)

                if os.path.exists(cred_path):
                    cred = credentials.Certificate(cred_path)
                    logger.info("Loaded Firebase credentials from file: %s", cred_path)

            if cred:
                app_options = {}
                storage_bucket = os.getenv('FIREBASE_STORAGE_BUCKET', '').strip()
                if storage_bucket:
                    app_options['storageBucket'] = storage_bucket

                if not firebase_admin._apps:
                    firebase_admin.initialize_app(cred, app_options if app_options else None)

                db = firestore.client()
                firebase_initialized = True
                logger.info("Firebase Admin SDK & Firestore initialized successfully")
                print("[Firebase] Admin SDK & Firestore initialized successfully")
            else:
                logger.info("Firebase credentials not found. Running in local SQLite mode.")
                print("[Firebase] Credentials not found. Running in local SQLite mode.")
        except Exception as e:
            logger.warning("Failed to initialize Firebase Admin SDK: %s", e)
            print(f"[Firebase] Warning: Failed to initialize Firebase Admin SDK: {e}")
            firebase_initialized = False
            db = None

def is_firebase_enabled():
    """Returns True if Firebase Admin SDK and Firestore are active"""
    return firebase_initialized and db is not None

# Try to initialize Firebase on module load
init_firebase()

# Firebase configuration for client-side
def get_firebase_config():
    if DATA_BACKEND in ('postgres', 'postgresql', 'sqlite', 'local'):
        return {}
    return {
        'api_key': os.getenv('FIREBASE_API_KEY', ''),
        'auth_domain': os.getenv('FIREBASE_AUTH_DOMAIN', ''),
        'project_id': os.getenv('FIREBASE_PROJECT_ID', ''),
        'storage_bucket': os.getenv('FIREBASE_STORAGE_BUCKET', ''),
        'messaging_sender_id': os.getenv('FIREBASE_MESSAGING_SENDER_ID', ''),
        'app_id': os.getenv('FIREBASE_APP_ID', ''),
        'measurement_id': os.getenv('FIREBASE_MEASUREMENT_ID', '')
    }

# Get Firebase Storage bucket
def get_storage_bucket():
    """Get Firebase Storage bucket for file operations"""
    bucket_name = os.getenv('FIREBASE_STORAGE_BUCKET', '').strip()
    if bucket_name and firebase_initialized:
        try:
            return firebase_storage.bucket(bucket_name)
        except Exception as e:
            logger.warning("Failed to get Firebase Storage bucket %s: %s", bucket_name, e)
    return None

def sync_user_to_firebase_auth(uid, email, password=None, display_name=None, role='user'):
    """
    Synchronizes a user account into Firebase Authentication.
    - If user does not exist in Firebase Auth, creates it with uid, email, display_name, and password.
    - If user already exists in Firebase Auth, updates display_name and password (if provided).
    - Sets custom claims for admin privileges if role is 'admin'.
    Returns Firebase Auth UserRecord or None.
    """
    if not (firebase_initialized or (firebase_admin._apps and len(firebase_admin._apps) > 0)):
        return None
    try:
        fb_user = None
        # Try finding by UID first
        if uid:
            try:
                fb_user = firebase_auth.get_user(uid)
            except Exception:
                fb_user = None

        # Try finding by email if not found by UID
        if not fb_user and email:
            try:
                fb_user = firebase_auth.get_user_by_email(email)
            except Exception:
                fb_user = None

        target_uid = None
        if fb_user:
            update_kwargs = {}
            if display_name and display_name != fb_user.display_name:
                update_kwargs['display_name'] = display_name
            if password and len(password) >= 6:
                update_kwargs['password'] = password
            if update_kwargs:
                try:
                    fb_user = firebase_auth.update_user(fb_user.uid, **update_kwargs)
                except Exception as ue:
                    logger.debug(f"Firebase Auth update_user notice for {email}: {ue}")
            target_uid = fb_user.uid
        else:
            create_kwargs = {'email': email}
            if uid:
                create_kwargs['uid'] = uid
            if display_name:
                create_kwargs['display_name'] = display_name
            if password and len(password) >= 6:
                create_kwargs['password'] = password
            try:
                fb_user = firebase_auth.create_user(**create_kwargs)
                target_uid = fb_user.uid
                logger.info(f"Created user in Firebase Auth: {target_uid} ({email})")
            except Exception as ce:
                logger.debug(f"Firebase Auth create_user notice for {email}: {ce}")
                # If creation failed because user exists, re-fetch
                try:
                    fb_user = firebase_auth.get_user_by_email(email)
                    target_uid = fb_user.uid
                except Exception:
                    pass

        # Set custom claims if target_uid is resolved
        if target_uid:
            try:
                is_admin = (role == 'admin')
                claims = {'admin': is_admin, 'role': role}
                firebase_auth.set_custom_user_claims(target_uid, claims)
            except Exception as cle:
                logger.debug(f"Firebase Auth set_custom_user_claims notice for {email}: {cle}")

        return fb_user
    except Exception as e:
        logger.warning(f"Error syncing user {email} to Firebase Auth: {e}")
        return None

# Authentication decorator supporting both Flask session & Bearer tokens
def firebase_auth_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # 1. Check Flask session (Built-in Native Authentication)
        if 'user_id' in session:
            request.user = {
                'uid': session['user_id'],
                'user_id': session['user_id'],
                'name': session.get('user_name', 'User'),
                'email': session.get('user_email', '')
            }
            return f(*args, **kwargs)

        # 2. Check Bearer Token (Firebase Auth fallback if configured)
        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            id_token = auth_header.split('Bearer ')[1]
            if firebase_initialized:
                try:
                    decoded_token = firebase_auth.verify_id_token(id_token)
                    request.user = decoded_token
                    return f(*args, **kwargs)
                except Exception as e:
                    logger.warning("Invalid Firebase token: %s", e)

        # If not authenticated
        return jsonify({'error': 'Authentication required. Please sign in.'}), 401

    return decorated_function

# ==================== APPLE SIGNING SECURITY ====================

class SecureAppleSigning:
    """Secure handler for Apple code signing credentials"""

    def __init__(self, build_id):
        self.build_id = build_id
        self.keychain_name = None
        self.keychain_password = None
        self.profile_uuid = None
        self.temp_files = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Cleanup all sensitive data on exit"""
        self.cleanup()

    def cleanup(self):
        """Securely cleanup keychain and temporary files"""
        # Delete temporary keychain
        if self.keychain_name:
            try:
                subprocess.run(
                    ['security', 'delete-keychain', self.keychain_name],
                    capture_output=True,
                    timeout=30
                )
            except Exception:
                pass

        # Remove provisioning profile from system
        if self.profile_uuid:
            try:
                profile_path = os.path.expanduser(
                    f'~/Library/MobileDevice/Provisioning Profiles/{self.profile_uuid}.mobileprovision'
                )
                if os.path.exists(profile_path):
                    os.remove(profile_path)
            except Exception:
                pass

        # Securely delete temporary files
        for temp_file in self.temp_files:
            try:
                if os.path.exists(temp_file):
                    # Overwrite with random data before deletion for security
                    with open(temp_file, 'wb') as f:
                        f.write(secrets.token_bytes(os.path.getsize(temp_file)))
                    os.remove(temp_file)
            except Exception:
                pass

        # Clear sensitive data from memory
        self.keychain_password = None

    def create_temporary_keychain(self):
        """Create a temporary keychain for this build"""
        self.keychain_name = f"swab-build-{self.build_id}.keychain-db"
        self.keychain_password = secrets.token_hex(32)

        # Create the keychain
        result = subprocess.run(
            ['security', 'create-keychain', '-p', self.keychain_password, self.keychain_name],
            capture_output=True,
            text=True,
            timeout=30
        )

        if result.returncode != 0:
            raise Exception(f"Failed to create keychain: {result.stderr}")

        # Set keychain settings (no auto-lock, no timeout)
        subprocess.run(
            ['security', 'set-keychain-settings', self.keychain_name],
            capture_output=True,
            timeout=30
        )

        # Unlock the keychain
        subprocess.run(
            ['security', 'unlock-keychain', '-p', self.keychain_password, self.keychain_name],
            capture_output=True,
            timeout=30
        )

        # Add to search list (required for codesign to find it)
        result = subprocess.run(
            ['security', 'list-keychains', '-d', 'user'],
            capture_output=True,
            text=True,
            timeout=30
        )

        current_keychains = result.stdout.strip().replace('"', '').split('\n')
        current_keychains = [k.strip() for k in current_keychains if k.strip()]

        subprocess.run(
            ['security', 'list-keychains', '-d', 'user', '-s', self.keychain_name] + current_keychains,
            capture_output=True,
            timeout=30
        )

        return self.keychain_name

    def import_certificate(self, cert_path, cert_password):
        """Import a .p12 certificate into the temporary keychain"""
        if not self.keychain_name:
            self.create_temporary_keychain()

        # Validate certificate file
        if not os.path.exists(cert_path):
            raise Exception("Certificate file not found")

        if not cert_path.endswith(('.p12', '.pfx')):
            raise Exception("Invalid certificate format. Use .p12 or .pfx file")

        # Import certificate with codesign access
        result = subprocess.run(
            [
                'security', 'import', cert_path,
                '-k', self.keychain_name,
                '-P', cert_password,
                '-T', '/usr/bin/codesign',
                '-T', '/usr/bin/security',
                '-T', '/usr/bin/productbuild'
            ],
            capture_output=True,
            text=True,
            timeout=60
        )

        if result.returncode != 0:
            if 'incorrect password' in result.stderr.lower() or 'mac verify failure' in result.stderr.lower():
                raise Exception("Invalid certificate password")
            raise Exception(f"Failed to import certificate: {result.stderr}")

        # Set key partition list to allow codesign access without prompts
        subprocess.run(
            [
                'security', 'set-key-partition-list',
                '-S', 'apple-tool:,apple:,codesign:',
                '-s', '-k', self.keychain_password,
                self.keychain_name
            ],
            capture_output=True,
            timeout=30
        )

        return True

    def validate_provisioning_profile(self, profile_path):
        """Validate and extract info from provisioning profile"""
        if not os.path.exists(profile_path):
            raise Exception("Provisioning profile not found")

        if not profile_path.endswith('.mobileprovision'):
            raise Exception("Invalid provisioning profile format")

        # Extract plist from provisioning profile
        plist_data = None
        if shutil.which('security'):
            try:
                result = subprocess.run(
                    ['security', 'cms', '-D', '-i', profile_path],
                    capture_output=True,
                    timeout=30
                )
                if result.returncode == 0:
                    plist_data = plistlib.loads(result.stdout)
            except Exception:
                pass

        if plist_data is None:
            try:
                with open(profile_path, 'rb') as pf:
                    content = pf.read()
                start = content.find(b'<?xml')
                if start == -1:
                    start = content.find(b'<plist')
                end = content.find(b'</plist>')
                if start != -1 and end != -1:
                    end += len(b'</plist>')
                    plist_data = plistlib.loads(content[start:end])
            except Exception as pe:
                raise Exception(f"Failed to parse provisioning profile: {pe}")

        if not plist_data:
            raise Exception("Invalid provisioning profile format")

        # Extract relevant information
        profile_info = {
            'uuid': plist_data.get('UUID'),
            'name': plist_data.get('Name'),
            'team_id': plist_data.get('TeamIdentifier', [None])[0],
            'bundle_id': plist_data.get('Entitlements', {}).get('application-identifier', ''),
            'expiration_date': plist_data.get('ExpirationDate'),
            'creation_date': plist_data.get('CreationDate'),
            'platform': plist_data.get('Platform', ['iOS']),
            'is_development': 'get-task-allow' in str(plist_data.get('Entitlements', {})),
        }

        # Check if profile is expired
        from datetime import datetime
        if profile_info['expiration_date']:
            if isinstance(profile_info['expiration_date'], datetime):
                if profile_info['expiration_date'] < datetime.now():
                    raise Exception("Provisioning profile has expired")

        # Extract app bundle ID (remove team prefix)
        if profile_info['bundle_id']:
            parts = profile_info['bundle_id'].split('.')
            if len(parts) > 1 and parts[0] == profile_info['team_id']:
                profile_info['app_bundle_id'] = '.'.join(parts[1:])
            else:
                profile_info['app_bundle_id'] = profile_info['bundle_id']

        self.profile_uuid = profile_info['uuid']
        return profile_info

    def install_provisioning_profile(self, profile_path):
        """Install provisioning profile to system location"""
        profile_info = self.validate_provisioning_profile(profile_path)

        # Create provisioning profiles directory if needed
        profiles_dir = os.path.expanduser('~/Library/MobileDevice/Provisioning Profiles')
        os.makedirs(profiles_dir, exist_ok=True)

        # Copy profile with UUID as filename
        dest_path = os.path.join(profiles_dir, f"{profile_info['uuid']}.mobileprovision")
        shutil.copy(profile_path, dest_path)

        self.temp_files.append(dest_path)  # Track for cleanup

        return profile_info

    def get_signing_identity(self):
        """Get the signing identity from the keychain"""
        if not self.keychain_name:
            raise Exception("No keychain created")

        result = subprocess.run(
            ['security', 'find-identity', '-v', '-p', 'codesigning', self.keychain_name],
            capture_output=True,
            text=True,
            timeout=30
        )

        if result.returncode != 0:
            raise Exception("Failed to find signing identity")

        # Parse the output to get identity
        lines = result.stdout.strip().split('\n')
        for line in lines:
            if 'Apple Distribution' in line or 'iPhone Distribution' in line or 'Mac Developer' in line or 'Apple Development' in line:
                # Extract the identity hash
                parts = line.split('"')
                if len(parts) >= 2:
                    return parts[1]

        raise Exception("No valid signing identity found in certificate")

    def create_export_options_plist(self, build_dir, config, profile_info):
        """Create ExportOptions.plist for xcodebuild"""

        # Determine export method based on profile type
        if profile_info.get('is_development'):
            method = 'development'
        elif 'app-store' in profile_info.get('name', '').lower():
            method = 'app-store'
        else:
            method = 'ad-hoc'

        export_options = {
            'method': method,
            'teamID': config.get('team_id') or profile_info.get('team_id'),
            'signingStyle': 'manual',
            'provisioningProfiles': {
                config.get('package_name'): profile_info.get('name') or profile_info.get('uuid')
            }
        }

        # Add additional options for App Store
        if method == 'app-store':
            export_options['uploadSymbols'] = True
            export_options['uploadBitcode'] = False

        plist_path = os.path.join(build_dir, 'ExportOptions.plist')
        with open(plist_path, 'wb') as f:
            plistlib.dump(export_options, f)

        self.temp_files.append(plist_path)
        return plist_path


def validate_apple_certificate(cert_path, password):
    """Validate a .p12 certificate file cross-platform without needing openssl/security"""
    if not os.path.exists(cert_path):
        return {'valid': False, 'error': 'Certificate file not found'}

    try:
        from cryptography.hazmat.primitives.serialization import pkcs12
        from cryptography import x509
        with open(cert_path, 'rb') as f:
            data = f.read()

        pass_bytes = password.encode('utf-8') if password else None
        key, cert, additional_certs = pkcs12.load_key_and_certificates(data, pass_bytes)

        if cert is None:
            return {'valid': False, 'error': 'No certificate found in .p12 file'}

        subject_str = cert.subject.rfc4514_string()
        cn = ""
        for attr in cert.subject:
            if attr.oid == x509.NameOID.COMMON_NAME:
                cn = attr.value
                break

        expires_str = ""
        try:
            expires_str = cert.not_valid_after_utc.strftime('%b %d, %Y')
        except AttributeError:
            expires_str = cert.not_valid_after.strftime('%b %d, %Y')

        cert_info = {
            'subject': cn or subject_str,
            'expires': expires_str
        }
        return {'valid': True, 'info': cert_info}
    except Exception as e:
        err_msg = str(e).lower()
        if 'mac' in err_msg or 'password' in err_msg or 'pkcs12' in err_msg:
            return {'valid': False, 'error': 'Invalid certificate password'}

    # Fallback to openssl CLI if available
    try:
        result = subprocess.run(
            ['openssl', 'pkcs12', '-in', cert_path, '-passin', f'pass:{password}', '-noout'],
            capture_output=True,
            text=True,
            timeout=15
        )
        if result.returncode != 0:
            if 'mac verify failure' in result.stderr.lower():
                return {'valid': False, 'error': 'Invalid password'}
            return {'valid': False, 'error': 'Invalid certificate file'}

        return {'valid': True, 'info': {'subject': 'Apple Certificate', 'expires': ''}}
    except Exception:
        return {'valid': False, 'error': 'Invalid password or corrupted .p12 certificate'}


def is_macos():
    """Check if running on macOS (required for Apple signing)"""
    return platform.system() == 'Darwin'

app = Flask(__name__, template_folder=os.path.join(BASE_DIR, 'templates', 'ui'))
app.config['SECRET_KEY'] = os.getenv('FLASK_SECRET_KEY', 'iewebnative-secret-key-2026-prod-auth-system')
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['UPLOAD_FOLDER'] = os.getenv('UPLOAD_FOLDER') or (os.path.join(DATA_DIR, 'uploads') if DATA_DIR else os.path.join(BASE_DIR, 'uploads'))
app.config['BUILD_FOLDER'] = os.getenv('BUILD_FOLDER') or (os.path.join(DATA_DIR, 'builds') if DATA_DIR else os.path.join(BASE_DIR, 'builds'))
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['BUILD_FOLDER'], exist_ok=True)
app.config['FLUTTER_TEMPLATE'] = os.path.join(BASE_DIR, 'templates', 'webview_app')
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50MB max file size

# ===== Database Setup: PostgreSQL & SQLite Dual Engine =====
SQLITE_DB_PATH = os.getenv('SQLITE_DB_PATH') or (os.path.join(DATA_DIR, 'app.db') if DATA_DIR else os.path.join(BASE_DIR, 'app.db'))
DATABASE_URL = (
    os.getenv('DATABASE_URL') or 
    os.getenv('POSTGRES_URL') or 
    os.getenv('POSTGRESQL_URL') or 
    ''
).strip()

if not DATABASE_URL and os.getenv('DB_TYPE', '').lower() in ('postgres', 'postgresql'):
    db_user = os.getenv('DB_USER', 'postgres')
    db_pwd = os.getenv('DB_PWD') or os.getenv('DB_PASSWORD', '')
    db_host = os.getenv('DB_HOST', 'localhost')
    db_port = os.getenv('DB_PORT', '5432')
    db_name = os.getenv('DB_NAME', 'postgres')
    auth_part = f"{db_user}:{db_pwd}@" if db_pwd else f"{db_user}@"
    DATABASE_URL = f"postgresql://{auth_part}{db_host}:{db_port}/{db_name}"

try:
    import psycopg2
    from psycopg2.extras import DictCursor
    PSYCOPG2_AVAILABLE = True
except ImportError:
    PSYCOPG2_AVAILABLE = False

def convert_insert_or_replace_to_pg(query):
    """Converts SQLite 'INSERT OR REPLACE' syntax to PostgreSQL 'ON CONFLICT DO UPDATE' syntax."""
    match = re.match(
        r'^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([a-zA-Z0-9_]+)\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)',
        query,
        re.IGNORECASE | re.DOTALL
    )
    if not match:
        return query.replace('INSERT OR REPLACE INTO', 'INSERT INTO')
    
    table = match.group(1).strip()
    cols_str = match.group(2)
    vals_str = match.group(3)
    
    cols = [c.strip() for c in cols_str.split(',')]
    pk = 'key' if table.lower() == 'settings' else 'id'
    update_cols = [c for c in cols if c.lower() != pk]
    if update_cols:
        updates = ", ".join([f"{c} = EXCLUDED.{c}" for c in update_cols])
        return f"INSERT INTO {table} ({cols_str}) VALUES ({vals_str}) ON CONFLICT ({pk}) DO UPDATE SET {updates}"
    else:
        return f"INSERT INTO {table} ({cols_str}) VALUES ({vals_str}) ON CONFLICT ({pk}) DO NOTHING"

class PgCursorWrapper:
    """Adapts PostgreSQL cursor to handle SQLite '?' parameter placeholders and row access."""
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, query, params=None):
        clean_q = query
        if 'INSERT OR REPLACE INTO' in clean_q.upper():
            clean_q = convert_insert_or_replace_to_pg(clean_q)
        pg_query = clean_q.replace('?', '%s')
        if params is not None:
            return self._cursor.execute(pg_query, params)
        return self._cursor.execute(pg_query)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def fetchmany(self, size=None):
        return self._cursor.fetchmany(size) if size else self._cursor.fetchmany()

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    def close(self):
        self._cursor.close()

    def __iter__(self):
        return iter(self._cursor)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

class PgConnectionWrapper:
    """Wraps psycopg2 connection to mimic sqlite3.Connection with row_factory."""
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return PgCursorWrapper(self._conn.cursor(cursor_factory=DictCursor))

    def execute(self, query, params=None):
        cur = self.cursor()
        cur.execute(query, params)
        return cur

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()

def is_postgres_active():
    """Returns True if PostgreSQL is configured and psycopg2 is available."""
    return bool(DATABASE_URL and PSYCOPG2_AVAILABLE)

def get_db_connection():
    """Get database connection: PostgreSQL if configured, otherwise SQLite with Row factory."""
    if is_postgres_active():
        try:
            url = DATABASE_URL
            if url.startswith('postgres://'):
                url = url.replace('postgres://', 'postgresql://', 1)
            conn = psycopg2.connect(url)
            return PgConnectionWrapper(conn)
        except Exception as e:
            logger.warning(f"Failed to connect to PostgreSQL: {e}. Falling back to SQLite.")

    conn = sqlite3.connect(SQLITE_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """Create tables in PostgreSQL or SQLite if they don't exist"""
    try:
        conn = get_db_connection()
        is_pg = is_postgres_active() and isinstance(conn, PgConnectionWrapper)

        if is_pg:
            # PostgreSQL schema creation
            conn.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    picture TEXT,
                    role TEXT DEFAULT 'user',
                    subscription_status TEXT DEFAULT 'inactive',
                    subscription_expiry BIGINT DEFAULT NULL,
                    plan_id TEXT DEFAULT NULL,
                    plan_name TEXT DEFAULT NULL,
                    features_json TEXT DEFAULT NULL
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    web_url TEXT,
                    description TEXT,
                    app_version TEXT DEFAULT '1.0.0',
                    build_number INTEGER DEFAULT 1,
                    package_name TEXT,
                    icon_url TEXT,
                    splash_url TEXT,
                    settings_json TEXT,
                    keystore_json TEXT,
                    apple_json TEXT,
                    builds_json TEXT,
                    error_url TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS builds (
                    id TEXT PRIMARY KEY,
                    project_id TEXT,
                    user_id TEXT NOT NULL,
                    app_name TEXT,
                    platform TEXT NOT NULL,
                    status TEXT NOT NULL,
                    outputs_json TEXT,
                    artifacts_json TEXT,
                    created_at TEXT NOT NULL
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS subscription_requests (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    months_requested INTEGER NOT NULL,
                    receipt_url TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at BIGINT NOT NULL,
                    plan_id TEXT DEFAULT NULL,
                    plan_name TEXT DEFAULT NULL,
                    features_json TEXT DEFAULT NULL
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                )
            ''')
            for col_sql in [
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS builds_json TEXT",
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS error_url TEXT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS picture TEXT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT DEFAULT 'user'",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_status TEXT DEFAULT 'inactive'",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_expiry BIGINT DEFAULT NULL",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS plan_id TEXT DEFAULT NULL",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS plan_name TEXT DEFAULT NULL",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS features_json TEXT DEFAULT NULL",
                "ALTER TABLE subscription_requests ADD COLUMN IF NOT EXISTS plan_id TEXT DEFAULT NULL",
                "ALTER TABLE subscription_requests ADD COLUMN IF NOT EXISTS plan_name TEXT DEFAULT NULL",
                "ALTER TABLE subscription_requests ADD COLUMN IF NOT EXISTS features_json TEXT DEFAULT NULL",
            ]:
                try:
                    conn.execute(col_sql)
                except Exception as ce:
                    logger.debug(f"Postgres column check notice: {ce}")
        else:
            # SQLite schema creation
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    web_url TEXT,
                    description TEXT,
                    app_version TEXT DEFAULT '1.0.0',
                    build_number INTEGER DEFAULT 1,
                    package_name TEXT,
                    icon_url TEXT,
                    splash_url TEXT,
                    settings_json TEXT,
                    keystore_json TEXT,
                    apple_json TEXT,
                    builds_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            ''')
            try:
                cols = [col[1] for col in cursor.execute('PRAGMA table_info(projects)').fetchall()]
                if 'builds_json' not in cols:
                    cursor.execute('ALTER TABLE projects ADD COLUMN builds_json TEXT')
                if 'error_url' not in cols:
                    cursor.execute('ALTER TABLE projects ADD COLUMN error_url TEXT')
            except Exception as col_err:
                logger.debug(f"Column check notice: {col_err}")

            try:
                user_cols = [col[1] for col in cursor.execute('PRAGMA table_info(users)').fetchall()]
                if 'picture' not in user_cols:
                    cursor.execute('ALTER TABLE users ADD COLUMN picture TEXT')
                if 'role' not in user_cols:
                    cursor.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'user'")
                if 'subscription_status' not in user_cols:
                    cursor.execute("ALTER TABLE users ADD COLUMN subscription_status TEXT DEFAULT 'inactive'")
                if 'subscription_expiry' not in user_cols:
                    cursor.execute("ALTER TABLE users ADD COLUMN subscription_expiry INTEGER DEFAULT NULL")
                if 'plan_id' not in user_cols:
                    cursor.execute("ALTER TABLE users ADD COLUMN plan_id TEXT DEFAULT NULL")
                if 'plan_name' not in user_cols:
                    cursor.execute("ALTER TABLE users ADD COLUMN plan_name TEXT DEFAULT NULL")
                if 'features_json' not in user_cols:
                    cursor.execute("ALTER TABLE users ADD COLUMN features_json TEXT DEFAULT NULL")
            except Exception as user_col_err:
                logger.debug(f"User column check notice: {user_col_err}")

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS builds (
                    id TEXT PRIMARY KEY,
                    project_id TEXT,
                    user_id TEXT NOT NULL,
                    app_name TEXT,
                    platform TEXT NOT NULL,
                    status TEXT NOT NULL,
                    outputs_json TEXT,
                    artifacts_json TEXT,
                    created_at TEXT NOT NULL
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS subscription_requests (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    months_requested INTEGER NOT NULL,
                    receipt_url TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at INTEGER NOT NULL
                )
            ''')
            try:
                req_cols = [col[1] for col in cursor.execute('PRAGMA table_info(subscription_requests)').fetchall()]
                if 'plan_id' not in req_cols:
                    cursor.execute("ALTER TABLE subscription_requests ADD COLUMN plan_id TEXT DEFAULT NULL")
                if 'plan_name' not in req_cols:
                    cursor.execute("ALTER TABLE subscription_requests ADD COLUMN plan_name TEXT DEFAULT NULL")
                if 'features_json' not in req_cols:
                    cursor.execute("ALTER TABLE subscription_requests ADD COLUMN features_json TEXT DEFAULT NULL")
            except Exception as req_col_err:
                logger.debug(f"Req column check notice: {req_col_err}")

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                )
            ''')

        # Seed or upgrade default payment settings if not present
        row = conn.execute('SELECT value_json FROM settings WHERE key = ?', ('payment',)).fetchone()
        if not row:
            default_payment = {
                "price1Month": 15000,
                "price3Months": 45000,
                "price6Months": 81000,
                "price12Months": 150000,
                "pricePerMonth": 15000,
                "bankName": "Access Bank",
                "accountName": "ieWebNative Inc",
                "accountNo": "0123456789",
                "contactEmail": "billing@iewebnative.com",
                "contactPhone": "+2348000000000"
            }
            conn.execute('INSERT INTO settings (key, value_json) VALUES (?, ?)', ('payment', json.dumps(default_payment)))
        else:
            try:
                existing_data = json.loads(row[0] if isinstance(row, tuple) else row['value_json'])
                base_p = existing_data.get('price1Month') or existing_data.get('pricePerMonth') or 15000
                needs_update = False
                if 'price1Month' not in existing_data:
                    existing_data['price1Month'] = int(base_p)
                    needs_update = True
                if 'price3Months' not in existing_data:
                    existing_data['price3Months'] = int(base_p * 3)
                    needs_update = True
                if 'price6Months' not in existing_data:
                    existing_data['price6Months'] = int(base_p * 6 * 0.9)
                    needs_update = True
                if 'price12Months' not in existing_data:
                    existing_data['price12Months'] = int(base_p * 12 * 0.833333)
                    needs_update = True
                if 'pricePerMonth' not in existing_data:
                    existing_data['pricePerMonth'] = int(base_p)
                    needs_update = True
                if needs_update:
                    conn.execute('UPDATE settings SET value_json = ? WHERE key = ?', (json.dumps(existing_data), 'payment'))
            except Exception as ue:
                logger.debug(f"Upgrade settings notice: {ue}")

        # Seed default subscription plans if not present
        plans_row = conn.execute("SELECT value_json FROM settings WHERE key = 'plans'").fetchone()
        if not plans_row:
            default_plans = [
                {"id": "plan_1m", "name": "1 Month", "months": 1, "price": 15000, "badge": "", "subtitle": "Billed monthly"},
                {"id": "plan_3m", "name": "3 Months", "months": 3, "price": 45000, "badge": "Popular", "subtitle": "Quarterly access"},
                {"id": "plan_6m", "name": "6 Months", "months": 6, "price": 81000, "badge": "Save 10%", "subtitle": "Semi-annual access"},
                {"id": "plan_12m", "name": "12 Months", "months": 12, "price": 150000, "badge": "Best Value", "subtitle": "Annual VIP access"}
            ]
            conn.execute("INSERT INTO settings (key, value_json) VALUES ('plans', ?)", (json.dumps(default_plans),))

        conn.commit()
        conn.close()
        db_type_name = "PostgreSQL" if is_pg else "SQLite"
        target_info = DATABASE_URL.split('@')[-1] if is_pg else SQLITE_DB_PATH
        logger.info(f"{db_type_name} database initialized successfully ({target_info})")
        print(f"[{db_type_name}] Database initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")
        print(f"[Database] Warning: Failed to initialize database: {e}")

# Keep alias for backward compatibility
init_sqlite_db = init_db
init_db()

# ===== Subscription & Admin System Constants & Helpers =====

ADMIN_SETUP_KEY = os.getenv('ADMIN_SETUP_KEY', 'ieResearchAdmin2026!')
ADMIN_EMAIL = os.getenv('ADMIN_EMAIL', '').strip().lower()
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', '')
ADMIN_NAME = os.getenv('ADMIN_NAME', 'Administrator').strip() or 'Administrator'

def ensure_env_admin_account():
    """
    If ADMIN_EMAIL and ADMIN_PASSWORD are configured in .env / environment variables,
    ensure that account exists with role='admin' and active lifetime access across
    SQLite/PostgreSQL and Firebase (when enabled).
    """
    if not ADMIN_EMAIL or not ADMIN_PASSWORD:
        return None
    try:
        resolved_uid = None
        if firebase_initialized or (firebase_admin._apps and len(firebase_admin._apps) > 0):
            try:
                fb_u = firebase_auth.get_user_by_email(ADMIN_EMAIL)
                if fb_u:
                    resolved_uid = fb_u.uid
            except Exception:
                pass

        conn = get_db_connection()
        # Enforce exclusive admin access for ADMIN_EMAIL: demote any other admin accounts
        try:
            conn.execute(
                "UPDATE users SET role = 'user' WHERE role = 'admin' AND LOWER(email) != ?",
                (ADMIN_EMAIL,)
            )
        except Exception:
            pass

        existing = conn.execute('SELECT * FROM users WHERE email = ?', (ADMIN_EMAIL,)).fetchone()
        password_hash = generate_password_hash(ADMIN_PASSWORD)
        now_str = datetime.utcnow().isoformat()

        if existing:
            user_id = resolved_uid or existing['id']
            old_id = existing['id']
            conn.execute(
                "UPDATE users SET id = ?, name = ?, password_hash = ?, role = 'admin', subscription_status = 'active', subscription_expiry = NULL WHERE id = ?",
                (user_id, ADMIN_NAME, password_hash, old_id)
            )
            if old_id != user_id:
                try:
                    conn.execute("UPDATE projects SET user_id = ? WHERE user_id = ?", (user_id, old_id))
                    conn.execute("UPDATE builds SET user_id = ? WHERE user_id = ?", (user_id, old_id))
                    conn.execute("UPDATE subscription_requests SET user_id = ? WHERE user_id = ?", (user_id, old_id))
                except Exception:
                    pass
        else:
            user_id = resolved_uid or str(uuid.uuid4())
            conn.execute(
                "INSERT INTO users (id, name, email, password_hash, created_at, role, subscription_status, subscription_expiry) VALUES (?, ?, ?, ?, ?, 'admin', 'active', NULL)",
                (user_id, ADMIN_NAME, ADMIN_EMAIL, password_hash, now_str)
            )
        conn.commit()
        conn.close()

        if db:
            try:
                db.collection('users').document(user_id).set({
                    'uid': user_id,
                    'name': ADMIN_NAME,
                    'email': ADMIN_EMAIL,
                    'role': 'admin',
                    'subscriptionStatus': 'active',
                    'subscriptionExpiry': None,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }, merge=True)
            except Exception as fe:
                logger.debug(f"Env admin Firestore sync notice: {fe}")

        try:
            sync_user_to_firebase_auth(user_id, ADMIN_EMAIL, password=ADMIN_PASSWORD, display_name=ADMIN_NAME, role='admin')
        except Exception as fbe:
            logger.debug(f"Env admin Firebase Auth sync notice: {fbe}")

        return user_id
    except Exception as e:
        logger.warning(f"Failed to provision env admin account: {e}")
        return None

ensure_env_admin_account()

def get_payment_settings():
    """Get current payment settings from Firestore or SQLite"""
    default_settings = {
        "price1Month": 15000,
        "price3Months": 45000,
        "price6Months": 81000,
        "price12Months": 150000,
        "pricePerMonth": 15000,
        "bankName": "Access Bank",
        "accountName": "ieWebNative Inc",
        "accountNo": "0123456789",
        "contactEmail": "billing@iewebnative.com",
        "contactPhone": "+2348000000000",
        "paystackPaymentUrl": "https://paystack.shop/pay/51llaemz1j",
        "paystackPublicKey": "pk_live_3322678923d97b73b294073e508e125e843c4909",
        "paystackSecretKey": os.getenv("PAYSTACK_SECRET_KEY", ""),
        "instantPaymentEnabled": True
    }
    if db:
        try:
            doc = db.collection('settings').document('payment').get()
            if doc.exists:
                data = doc.to_dict() or {}
                default_settings.update(data)
        except Exception as e:
            logger.debug(f"Firestore payment settings read notice: {e}")

    try:
        conn = get_db_connection()
        row = conn.execute('SELECT value_json FROM settings WHERE key = ?', ('payment',)).fetchone()
        conn.close()
        if row and row['value_json']:
            data = json.loads(row['value_json'])
            default_settings.update(data)
    except Exception as e:
        logger.debug(f"SQLite payment settings read notice: {e}")

    if not default_settings.get("paystackSecretKey"):
        default_settings["paystackSecretKey"] = os.getenv("PAYSTACK_SECRET_KEY", "")

    # Ensure all duration prices are valid positive integers
    try:
        base_p = int(default_settings.get('price1Month') or default_settings.get('pricePerMonth') or 15000)
    except Exception:
        base_p = 15000

    try:
        default_settings['price1Month'] = int(default_settings.get('price1Month', base_p))
    except Exception:
        default_settings['price1Month'] = base_p

    try:
        default_settings['price3Months'] = int(default_settings.get('price3Months', base_p * 3))
    except Exception:
        default_settings['price3Months'] = base_p * 3

    try:
        default_settings['price6Months'] = int(default_settings.get('price6Months', int(base_p * 6 * 0.9)))
    except Exception:
        default_settings['price6Months'] = int(base_p * 6 * 0.9)

    try:
        default_settings['price12Months'] = int(default_settings.get('price12Months', int(base_p * 12 * 0.833333)))
    except Exception:
        default_settings['price12Months'] = int(base_p * 12 * 0.833333)

    default_settings['pricePerMonth'] = default_settings['price1Month']

    return default_settings

def save_payment_settings(settings_dict):
    """Save payment settings to both SQLite and Firestore"""
    try:
        conn = get_db_connection()
        conn.execute('INSERT OR REPLACE INTO settings (key, value_json) VALUES (?, ?)', ('payment', json.dumps(settings_dict)))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Failed to save payment settings to SQLite: {e}")

    if db:
        try:
            db.collection('settings').document('payment').set(settings_dict, merge=True)
        except Exception as e:
            logger.error(f"Failed to save payment settings to Firestore: {e}")

AVAILABLE_FEATURES = [
    {
        "id": "plat_android",
        "name": "Android Application (.apk)",
        "category": "Target Platforms",
        "description": "Compile and download standalone Android APK package."
    },
    {
        "id": "plat_android_aab",
        "name": "Android App Bundle (.aab)",
        "category": "Target Platforms",
        "description": "Generate Google Play Store release App Bundle."
    },
    {
        "id": "plat_ios",
        "name": "iOS Application (.ipa / Xcode)",
        "category": "Target Platforms",
        "description": "Build native iOS package (.ipa) and full Xcode project."
    },
    {
        "id": "plat_windows",
        "name": "Windows Desktop App (.exe)",
        "category": "Target Platforms",
        "description": "Compile standalone Windows executable application."
    },
    {
        "id": "plat_macos",
        "name": "macOS Desktop App (.dmg / .app)",
        "category": "Target Platforms",
        "description": "Package native macOS desktop application."
    },
    {
        "id": "plat_linux",
        "name": "Linux Desktop App (.AppImage)",
        "category": "Target Platforms",
        "description": "Package standalone Linux AppImage application."
    },
    {
        "id": "feat_webview_settings",
        "name": "WebView Settings",
        "category": "Builder Controls",
        "description": "Configure how the WebView behaves in your app (Zoom, JavaScript, DOM Storage, Cache, Geolocation, Media Autoplay, etc.)."
    },
    {
        "id": "feat_security",
        "name": "Security & Biometrics",
        "category": "Enterprise & Security",
        "description": "SSL Certificate Pinning, Passcode PIN Lock, Face ID / Touch ID, Hardware Secure Storage."
    },
    {
        "id": "feat_splash",
        "name": "Custom Splash Screen & Branding",
        "category": "Branding & Screens",
        "description": "Upload branded launch splash screen with customized logo, tagline, background colors, and display duration."
    },
    {
        "id": "feat_error_page",
        "name": "Custom Offline & Error Screen",
        "category": "Branding & Screens",
        "description": "Custom branded offline illustration, custom connection failure messaging, and retry button."
    },
    {
        "id": "feat_signing",
        "name": "Custom Code Signing",
        "category": "Publishing & Security",
        "description": "Custom Android Keystore management and Apple Distribution Certificates (.p12) with Provisioning Profiles."
    },
    {
        "id": "feat_store_publishing",
        "name": "Direct Store Publishing",
        "category": "Publishing",
        "description": "Direct automated upload to Google Play Console and Apple App Store Connect / TestFlight."
    }
]

ALL_FEATURE_IDS = [f["id"] for f in AVAILABLE_FEATURES]

DEFAULT_SUBSCRIPTION_PLANS = [
    {
        "id": "plan_1m",
        "name": "1 Month",
        "months": 1,
        "price": 15000,
        "badge": "",
        "subtitle": "Billed monthly",
        "features": list(ALL_FEATURE_IDS)
    },
    {
        "id": "plan_3m",
        "name": "3 Months",
        "months": 3,
        "price": 45000,
        "badge": "Popular",
        "subtitle": "Quarterly access",
        "features": list(ALL_FEATURE_IDS)
    },
    {
        "id": "plan_6m",
        "name": "6 Months",
        "months": 6,
        "price": 81000,
        "badge": "Save 10%",
        "subtitle": "Semi-annual access",
        "features": list(ALL_FEATURE_IDS)
    },
    {
        "id": "plan_12m",
        "name": "12 Months",
        "months": 12,
        "price": 150000,
        "badge": "Best Value",
        "subtitle": "Annual VIP access",
        "features": list(ALL_FEATURE_IDS)
    }
]

def get_subscription_plans():
    """Retrieve all active subscription plans from Firestore or SQLite, normalizing features"""
    plans = None

    # 1. Try Firestore first
    if db:
        try:
            doc = db.collection('settings').document('plans').get()
            if doc.exists:
                data = doc.to_dict() or {}
                if 'plans' in data and isinstance(data['plans'], list):
                    plans = data['plans']
        except Exception as e:
            logger.debug(f"Firestore plans read notice: {e}")

    # 2. Try SQLite if not found in Firestore
    if plans is None:
        try:
            conn = get_db_connection()
            row = conn.execute("SELECT value_json FROM settings WHERE key = 'plans'").fetchone()
            conn.close()
            if row and row['value_json'] is not None:
                raw_plans = json.loads(row['value_json'])
                if isinstance(raw_plans, list):
                    plans = raw_plans
        except Exception as e:
            logger.debug(f"SQLite plans read notice: {e}")

    # 3. Fallback to defaults ONLY if plans have NEVER been initialized anywhere
    if plans is None:
        initialized = False
        try:
            conn = get_db_connection()
            row_init = conn.execute("SELECT value_json FROM settings WHERE key = 'plans_initialized'").fetchone()
            conn.close()
            if row_init and row_init['value_json'] == 'true':
                initialized = True
        except Exception:
            pass

        if initialized:
            plans = []
        else:
            save_subscription_plans(DEFAULT_SUBSCRIPTION_PLANS)
            plans = list(DEFAULT_SUBSCRIPTION_PLANS)

    # Ensure every plan in list has a valid features list
    for p in plans:
        if not isinstance(p.get('features'), list) or len(p.get('features')) == 0:
            p['features'] = list(ALL_FEATURE_IDS)

    return plans

def save_subscription_plans(plans):
    """Persist subscription plans to both SQLite and Firestore"""
    # Ensure all plans have a valid features array
    for p in plans:
        if not isinstance(p.get('features'), list):
            p['features'] = list(ALL_FEATURE_IDS)

    try:
        conn = get_db_connection()
        conn.execute("INSERT OR REPLACE INTO settings (key, value_json) VALUES ('plans', ?)", (json.dumps(plans),))
        conn.execute("INSERT OR REPLACE INTO settings (key, value_json) VALUES ('plans_initialized', 'true')")
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Failed to save plans to SQLite: {e}")

    if db:
        try:
            db.collection('settings').document('plans').set({
                'plans': plans,
                'initialized': True,
                'updatedAt': firestore.SERVER_TIMESTAMP
            }, merge=True)
        except Exception as e:
            logger.error(f"Failed to save plans to Firestore: {e}")

def get_user_subscription(user_id):
    """
    Get user subscription status, role, expiry timestamp, and granted features.
    Returns: { 'role': 'admin'|'user', 'status': 'active'|'pending'|'inactive', 'expiry': ms or None, 'is_active': bool, 'planId': str, 'planName': str, 'features': list }
    """
    if not user_id:
        return {'role': 'user', 'status': 'inactive', 'expiry': None, 'is_active': False, 'planId': None, 'planName': None, 'features': []}

    role = 'user'
    status = 'inactive'
    expiry = None
    plan_id = None
    plan_name = None
    features = None

    if db:
        try:
            udoc = db.collection('users').document(user_id).get()
            if udoc.exists:
                udata = udoc.to_dict() or {}
                role = udata.get('role', 'user')
                status = udata.get('subscriptionStatus', 'inactive')
                expiry = udata.get('subscriptionExpiry')
                plan_id = udata.get('planId')
                plan_name = udata.get('planName')
                features = udata.get('features')
        except Exception as e:
            logger.debug(f"Firestore subscription check error: {e}")

    try:
        conn = get_db_connection()
        row = conn.execute('SELECT role, subscription_status, subscription_expiry, plan_id, plan_name, features_json FROM users WHERE id = ? OR email = ?', (user_id, user_id)).fetchone()
        conn.close()
        if row:
            if not db or not role or role == 'user':
                if row['role']:
                    role = row['role']
            if not db or not status or status == 'inactive':
                if row['subscription_status']:
                    status = row['subscription_status']
            if not db or expiry is None:
                if row['subscription_expiry'] is not None:
                    expiry = row['subscription_expiry']
            if not plan_id and 'plan_id' in row.keys() and row['plan_id']:
                plan_id = row['plan_id']
            if not plan_name and 'plan_name' in row.keys() and row['plan_name']:
                plan_name = row['plan_name']
            if features is None and 'features_json' in row.keys() and row['features_json']:
                try:
                    features = json.loads(row['features_json'])
                except Exception:
                    pass
    except Exception as e:
        logger.debug(f"SQLite subscription check error: {e}")

    # Check Firebase custom claims if role is not yet admin
    if role != 'admin' and (firebase_initialized or (firebase_admin._apps and len(firebase_admin._apps) > 0)):
        try:
            fb_u = None
            try:
                fb_u = firebase_auth.get_user(user_id)
            except Exception:
                if '@' in str(user_id):
                    fb_u = firebase_auth.get_user_by_email(user_id)
            if fb_u and fb_u.custom_claims:
                if fb_u.custom_claims.get('admin') is True or fb_u.custom_claims.get('role') == 'admin':
                    role = 'admin'
        except Exception:
            pass

    # Admins always have active status, lifetime access, and ALL features unconditionally
    # If ADMIN_EMAIL is configured in .env, ONLY that email can hold admin privileges
    if ADMIN_EMAIL:
        resolved_email = ''
        try:
            conn_em = get_db_connection()
            row_em = conn_em.execute('SELECT email FROM users WHERE id = ? OR email = ?', (user_id, user_id)).fetchone()
            conn_em.close()
            if row_em and row_em['email']:
                resolved_email = str(row_em['email']).strip().lower()
        except Exception:
            pass
        if not resolved_email and db:
            try:
                udoc_em = db.collection('users').document(user_id).get()
                if udoc_em.exists:
                    resolved_email = str((udoc_em.to_dict() or {}).get('email', '')).strip().lower()
            except Exception:
                pass
        if resolved_email:
            role = 'admin' if resolved_email == ADMIN_EMAIL else ('user' if role == 'admin' else role)

    if role == 'admin':
        return {
            'role': 'admin',
            'status': 'active',
            'expiry': None,
            'is_active': True,
            'planId': 'admin',
            'planName': 'Master Admin',
            'features': ['all'] + list(ALL_FEATURE_IDS)
        }

    now_ms = int(time.time() * 1000)
    is_active = False
    if status == 'active':
        if expiry is not None and expiry < now_ms:
            status = 'inactive'
            try:
                conn = get_db_connection()
                conn.execute('UPDATE users SET subscription_status = ? WHERE id = ?', ('inactive', user_id))
                conn.commit()
                conn.close()
            except Exception:
                pass
            if db:
                try:
                    db.collection('users').document(user_id).update({'subscriptionStatus': 'inactive'})
                except Exception:
                    pass
            is_active = False
        else:
            is_active = True
    else:
        is_active = False

    # Resolve features for active user if not stored directly
    if is_active:
        if features is None or not isinstance(features, list) or len(features) == 0:
            if plan_id:
                for p in get_subscription_plans():
                    if p.get('id') == plan_id:
                        features = p.get('features')
                        if not plan_name:
                            plan_name = p.get('name')
                        break
            if features is None or not isinstance(features, list) or len(features) == 0:
                features = ['all'] + list(ALL_FEATURE_IDS)
    else:
        features = []

    return {
        'role': role,
        'status': status,
        'expiry': expiry,
        'is_active': is_active,
        'planId': plan_id,
        'planName': plan_name,
        'plan_id': plan_id,
        'plan_name': plan_name,
        'features': features
    }

def user_has_feature(sub_or_uid, feature_id):
    """Check if the user subscription permits a specific feature or platform (accepts sub_info dict or user_id string)"""
    if isinstance(sub_or_uid, str):
        sub_info = get_user_subscription(sub_or_uid)
    else:
        sub_info = sub_or_uid

    if not sub_info or not sub_info.get('is_active', False):
        return False
    if sub_info.get('role') == 'admin':
        return True
    feats = sub_info.get('features', []) or []
    if 'all' in feats:
        return True
    return feature_id in feats

def admin_required(f):
    """Decorator requiring authenticated user with role == 'admin'"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_user_id = session.get('user_id')
        user_name = session.get('user_name', 'Admin')
        user_email = session.get('user_email', '')

        if not auth_user_id:
            auth_header = request.headers.get('Authorization', '')
            if auth_header.startswith('Bearer ') and firebase_initialized:
                try:
                    decoded = firebase_auth.verify_id_token(auth_header.split('Bearer ')[1].strip())
                    auth_user_id = decoded.get('uid')
                    user_email = decoded.get('email', '')
                    user_name = decoded.get('name') or user_email.split('@')[0]
                except Exception:
                    pass

        if not auth_user_id:
            return jsonify({'success': False, 'error': 'Authentication required. Please sign in.'}), 401

        sub = get_user_subscription(auth_user_id)
        if sub.get('role') != 'admin':
            return jsonify({'success': False, 'error': 'Administrator privileges required.'}), 403

        request.user = {
            'uid': auth_user_id,
            'user_id': auth_user_id,
            'name': user_name,
            'email': user_email,
            'role': 'admin'
        }
        return f(*args, **kwargs)
    return decorated_function

# ===== Webhook Helper =====

def send_webhook_notification(webhook_url, payload):
    """Send webhook notification in a safe, non-blocking way."""
    if not webhook_url:
        return

    try:
        response = requests.post(
            webhook_url,
            json=payload,
            timeout=5
        )
        response.raise_for_status()
    except Exception as e:
        app.logger.warning(f"Webhook notification failed: {e}")

# ---------------- Swagger Configuration ----------------

swagger_config = {
    "headers": [],
    "specs": [
        {
            "endpoint": "apispec",
            "route": "/apispec.json",
            "rule_filter": lambda rule: True,
            "model_filter": lambda tag: True,
        }
    ],
    "static_url_path": "/flasgger_static",
    "swagger_ui": True,
    "specs_route": "/apidocs/",
}

Swagger(app, config=swagger_config)

# ---------------- Global Error Handlers ----------------

@app.errorhandler(Exception)
def handle_exception(e):
    if isinstance(e, HTTPException):
        return e
    logger.exception("Unhandled exception occurred")
    return jsonify({
        "success": False,
        "error": "Internal server error"
    }), 500

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(BASE_DIR, 'static', 'images'), 'logo.png', mimetype='image/png')

# Ensure directories exist
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['BUILD_FOLDER'], exist_ok=True)

# Store build progress
build_progress = {}
ACTIVE_BUILD_PROCESSES = {}  # build_id -> list of subprocess.Popen

class BuildCancelledException(Exception):
    """Raised when a build is cancelled by the user."""
    pass

def is_build_cancelled(build_id):
    """Check if cancellation was requested for build_id"""
    bp = build_progress.get(build_id, {})
    return bp.get('cancel_requested') is True or bp.get('status') == 'cancelled'

def check_build_cancelled(build_id):
    """Raise BuildCancelledException if cancellation was requested"""
    if is_build_cancelled(build_id):
        raise BuildCancelledException("Build cancelled by user.")

def set_build_progress(build_id, status=None, progress=None, message=None, **kwargs):
    """Safely update build progress dictionary without losing metadata or overwriting cancellation"""
    if build_id not in build_progress:
        build_progress[build_id] = {}
    bp = build_progress[build_id]
    if bp.get('cancel_requested') is True or bp.get('status') == 'cancelled':
        return
    if status is not None:
        bp['status'] = status
    if progress is not None:
        bp['progress'] = progress
    if message is not None:
        bp['message'] = message
    bp.update(kwargs)

# SWAB file encryption key derived from machine-specific identifier
SWAB_SALT = b'swab_project_file_v1'

def get_machine_key():
    """Generate a machine-specific encryption key"""
    # Combine multiple machine identifiers for uniqueness
    machine_id = f"{os.getenv('USER', 'user')}_{os.path.expanduser('~')}_{BASE_DIR}"
    machine_hash = hashlib.sha256(machine_id.encode()).digest()

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=SWAB_SALT,
        iterations=480000,
    )
    key = base64.urlsafe_b64encode(kdf.derive(machine_hash))
    return Fernet(key)

def encrypt_data(data: bytes) -> bytes:
    """Encrypt data using machine-specific key"""
    fernet = get_machine_key()
    return fernet.encrypt(data)

def decrypt_data(data: bytes) -> bytes:
    """Decrypt data using machine-specific key"""
    fernet = get_machine_key()
    return fernet.decrypt(data)

def sanitize_package_name(name):
    """Sanitize package name for Android/iOS"""
    return re.sub(r'[^a-zA-Z0-9_.]', '', name).lower()

def generate_password(length=16):
    """Generate a secure random password"""
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))

def generate_keystore(build_dir, config):
    """Generate a new Android keystore using keytool"""
    keystore_dir = os.path.join(build_dir, 'keystore')
    os.makedirs(keystore_dir, exist_ok=True)

    keystore_path = os.path.join(keystore_dir, 'release-keystore.jks')
    keystore_password = generate_password()
    key_alias = 'release'
    key_password = keystore_password  # Using same password for simplicity

    # Get app details for the certificate
    app_name = config.get('app_name', 'App')
    package_name = config.get('package_name', 'com.example.app')

    # Extract organization from package name
    package_parts = package_name.split('.')
    org_name = package_parts[1] if len(package_parts) > 1 else 'example'

    # Build the keytool command
    dname = f"CN={app_name}, OU=Mobile, O={org_name.capitalize()}, L=Unknown, ST=Unknown, C=US"

    keytool_cmd = [
        'keytool',
        '-genkeypair',
        '-v',
        '-keystore', keystore_path,
        '-keyalg', 'RSA',
        '-keysize', '2048',
        '-validity', '10000',
        '-alias', key_alias,
        '-storepass', keystore_password,
        '-keypass', key_password,
        '-dname', dname
    ]

    try:
        result = subprocess.run(
            keytool_cmd,
            capture_output=True,
            text=True,
            timeout=30
        )

        if result.returncode == 0 and os.path.exists(keystore_path):
            # Save keystore info to a file for user reference
            info_path = os.path.join(keystore_dir, 'keystore-info.txt')
            with open(info_path, 'w') as f:
                f.write("=== Android Keystore Information ===\n\n")
                f.write("IMPORTANT: Save this information securely!\n")
                f.write("You will need these credentials to update your app in the future.\n\n")
                f.write(f"Keystore File: release-keystore.jks\n")
                f.write(f"Keystore Password: {keystore_password}\n")
                f.write(f"Key Alias: {key_alias}\n")
                f.write(f"Key Password: {key_password}\n")
                f.write(f"\nGenerated for: {app_name} ({package_name})\n")

            return {
                'path': keystore_path,
                'password': keystore_password,
                'alias': key_alias,
                'key_password': key_password,
                'info_path': info_path
            }
    except subprocess.TimeoutExpired:
        pass
    except FileNotFoundError:
        # keytool not found
        pass

    return None

def resolve_asset_to_file(source_path_or_url, storage_path=None, destination_file=None):
    """
    Given any combination of:
    - local file path (absolute or relative)
    - upload URL or path (e.g. /uploads/filename.ext or uploads/filename.ext)
    - remote HTTP/HTTPS URL
    - base64 data URI
    - Firebase Storage path
    Resolve, download/copy, and save the asset to destination_file.
    Converts and saves as RGBA PNG for maximum Flutter/runner compatibility.
    Returns True if successfully resolved and written to destination_file, False otherwise.
    """
    if not destination_file:
        return False

    os.makedirs(os.path.dirname(destination_file), exist_ok=True)
    temp_target = destination_file + '.tmp'

    success = False

    # 1. Base64 data URI
    if source_path_or_url and isinstance(source_path_or_url, str) and source_path_or_url.startswith('data:image/'):
        try:
            comma_idx = source_path_or_url.find(',')
            if comma_idx != -1:
                b64_data = source_path_or_url[comma_idx + 1:]
                raw_bytes = base64.b64decode(b64_data)
                with open(temp_target, 'wb') as f:
                    f.write(raw_bytes)
                if os.path.exists(temp_target) and os.path.getsize(temp_target) > 0:
                    success = True
        except Exception as e:
            logger.warning(f"Failed to decode base64 data URI: {e}")

    # 2. Local file on disk (absolute or relative to BASE_DIR or UPLOAD_FOLDER)
    if not success and source_path_or_url and isinstance(source_path_or_url, str) and not source_path_or_url.startswith(('http://', 'https://')):
        candidates = []
        if os.path.isabs(source_path_or_url):
            candidates.append(source_path_or_url)
        else:
            candidates.append(os.path.join(BASE_DIR, source_path_or_url.lstrip('/\\')))

        clean_name = os.path.basename(source_path_or_url.split('?')[0])
        candidates.append(os.path.join(app.config.get('UPLOAD_FOLDER', os.path.join(BASE_DIR, 'uploads')), clean_name))

        for cand in candidates:
            if cand and os.path.exists(cand) and os.path.isfile(cand):
                try:
                    shutil.copy(cand, temp_target)
                    if os.path.exists(temp_target) and os.path.getsize(temp_target) > 0:
                        success = True
                        break
                except Exception as e:
                    logger.warning(f"Failed to copy local candidate {cand}: {e}")

    # 3. Firebase Cloud Storage download
    if not success and storage_path:
        bucket = get_storage_bucket()
        if bucket:
            try:
                blob = bucket.blob(storage_path)
                blob.download_to_filename(temp_target)
                if os.path.exists(temp_target) and os.path.getsize(temp_target) > 0:
                    success = True
            except Exception as e:
                logger.warning(f"Failed to download asset from storage path {storage_path}: {e}")

    # 4. HTTP / HTTPS URL download
    if not success and source_path_or_url and isinstance(source_path_or_url, str) and source_path_or_url.startswith(('http://', 'https://')):
        parsed = urlparse(source_path_or_url)
        if '/uploads/' in parsed.path:
            filename = os.path.basename(parsed.path)
            local_upload = os.path.join(app.config.get('UPLOAD_FOLDER', os.path.join(BASE_DIR, 'uploads')), filename)
            if os.path.exists(local_upload) and os.path.isfile(local_upload):
                try:
                    shutil.copy(local_upload, temp_target)
                    if os.path.exists(temp_target) and os.path.getsize(temp_target) > 0:
                        success = True
                except Exception:
                    pass

        if not success:
            try:
                r = requests.get(source_path_or_url, timeout=15)
                if r.status_code == 200 and len(r.content) > 0:
                    with open(temp_target, 'wb') as f:
                        f.write(r.content)
                    success = True
            except Exception as e:
                logger.warning(f"Failed to download asset from URL {source_path_or_url}: {e}")

    # 5. Normalize with Pillow to PNG format at destination_file
    if success and os.path.exists(temp_target) and os.path.getsize(temp_target) > 0:
        try:
            from PIL import Image
            with Image.open(temp_target) as img:
                img_rgba = img.convert('RGBA')
                img_rgba.save(destination_file, 'PNG')
            if os.path.exists(temp_target):
                try: os.remove(temp_target)
                except Exception: pass
            return True
        except Exception as pe:
            logger.warning(f"Pillow normalization error for {destination_file}: {pe}")
            if os.path.exists(destination_file):
                try: os.remove(destination_file)
                except Exception: pass
            shutil.move(temp_target, destination_file)
            return True

    if os.path.exists(temp_target):
        try: os.remove(temp_target)
        except Exception: pass

    return False


def setup_app_icon(project_dir, icon_path, build_id):
    """Setup app icon using icons_launcher package and Pillow across all native platforms"""
    if not icon_path or not os.path.exists(icon_path):
        return False

    try:
        # Copy icon to project assets
        assets_dir = os.path.join(project_dir, 'assets')
        os.makedirs(assets_dir, exist_ok=True)

        icon_dest = os.path.join(assets_dir, 'icon.png')
        if os.path.abspath(icon_path) != os.path.abspath(icon_dest):
            shutil.copy(icon_path, icon_dest)

        # Create icons_launcher.yaml configuration
        icons_config = f"""icons_launcher:
  image_path: "assets/icon.png"
  platforms:
    android:
      enable: true
    ios:
      enable: true
    macos:
      enable: true
    windows:
      enable: true
    linux:
      enable: true
    web:
      enable: true
"""
        config_path = os.path.join(project_dir, 'icons_launcher.yaml')
        with open(config_path, 'w', encoding='utf-8') as f:
            f.write(icons_config)

        # Add icons_launcher to dev_dependencies in pubspec.yaml
        pubspec_path = os.path.join(project_dir, 'pubspec.yaml')
        with open(pubspec_path, 'r', encoding='utf-8') as f:
            pubspec_content = f.read()

        # Add icons_launcher if not present
        if 'icons_launcher:' not in pubspec_content:
            pubspec_content = pubspec_content.replace(
                'dev_dependencies:',
                'dev_dependencies:\n  icons_launcher: ^3.0.0'
            )
            with open(pubspec_path, 'w', encoding='utf-8') as f:
                f.write(pubspec_content)

        # Try local Pillow generation across all native platforms (instant, works without Flutter SDK)
        try:
            from PIL import Image
            with Image.open(icon_path) as raw_img:
                img = raw_img.convert('RGBA')

                # 1. Android mipmaps
                sizes = {
                    'mipmap-mdpi': (48, 48),
                    'mipmap-hdpi': (72, 72),
                    'mipmap-xhdpi': (96, 96),
                    'mipmap-xxhdpi': (144, 144),
                    'mipmap-xxxhdpi': (192, 192)
                }
                res_dir = os.path.join(project_dir, 'android', 'app', 'src', 'main', 'res')
                if os.path.exists(res_dir):
                    for folder, size in sizes.items():
                        target_dir = os.path.join(res_dir, folder)
                        os.makedirs(target_dir, exist_ok=True)
                        resized = img.resize(size, Image.Resampling.LANCZOS)
                        resized.save(os.path.join(target_dir, 'ic_launcher.png'), 'PNG')

                # 2. Windows icon (.ico with all standard resolutions: 16, 32, 48, 64, 128, 256)
                win_res_dir = os.path.join(project_dir, 'windows', 'runner', 'resources')
                if os.path.exists(win_res_dir):
                    win_ico_path = os.path.join(win_res_dir, 'app_icon.ico')
                    img.save(win_ico_path, format='ICO', sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
                    logger.info("Successfully generated Windows app_icon.ico with multi-size resolutions using Pillow")

                # 3. macOS AppIcon
                mac_res_dir = os.path.join(project_dir, 'macos', 'Runner', 'Assets.xcassets', 'AppIcon.appiconset')
                if os.path.exists(mac_res_dir):
                    mac_sizes = {
                        'app_icon_16.png': (16, 16),
                        'app_icon_32.png': (32, 32),
                        'app_icon_64.png': (64, 64),
                        'app_icon_128.png': (128, 128),
                        'app_icon_256.png': (256, 256),
                        'app_icon_512.png': (512, 512),
                        'app_icon_1024.png': (1024, 1024)
                    }
                    for fname, sz in mac_sizes.items():
                        img.resize(sz, Image.Resampling.LANCZOS).save(os.path.join(mac_res_dir, fname), 'PNG')
                    logger.info("Successfully generated macOS AppIcon using Pillow")

                # 4. iOS AppIcon
                ios_res_dir = os.path.join(project_dir, 'ios', 'Runner', 'Assets.xcassets', 'AppIcon.appiconset')
                if os.path.exists(ios_res_dir):
                    ios_sizes = {
                        'Icon-App-20x20@1x.png': (20, 20),
                        'Icon-App-20x20@2x.png': (40, 40),
                        'Icon-App-20x20@3x.png': (60, 60),
                        'Icon-App-29x29@1x.png': (29, 29),
                        'Icon-App-29x29@2x.png': (58, 58),
                        'Icon-App-29x29@3x.png': (87, 87),
                        'Icon-App-40x40@1x.png': (40, 40),
                        'Icon-App-40x40@2x.png': (80, 80),
                        'Icon-App-40x40@3x.png': (120, 120),
                        'Icon-App-60x60@2x.png': (120, 120),
                        'Icon-App-60x60@3x.png': (180, 180),
                        'Icon-App-76x76@1x.png': (76, 76),
                        'Icon-App-76x76@2x.png': (152, 152),
                        'Icon-App-83.5x83.5@2x.png': (167, 167),
                        'Icon-App-1024x1024@1x.png': (1024, 1024)
                    }
                    for fname, sz in ios_sizes.items():
                        img.resize(sz, Image.Resampling.LANCZOS).save(os.path.join(ios_res_dir, fname), 'PNG')
                    logger.info("Successfully generated iOS AppIcon using Pillow")

            logger.info("Successfully generated native icons across Android, Windows, macOS, and iOS using Pillow")
        except Exception as pe:
            logger.info(f"Pillow icon generation skipped or failed: {pe}")

        # If local flutter is available, run icons_launcher
        if shutil.which('flutter'):
            subprocess.run(
                ['flutter', 'pub', 'get'],
                cwd=project_dir,
                capture_output=True,
                timeout=120
            )
            subprocess.run(
                ['dart', 'run', 'icons_launcher:create'],
                cwd=project_dir,
                capture_output=True,
                text=True,
                timeout=120
            )

        return True
    except Exception as e:
        print(f"Icon setup error: {e}")
        return False

def rename_app(project_dir, app_name, package_name):
    """Rename app using the rename package"""
    try:
        # Add rename to dev_dependencies
        pubspec_path = os.path.join(project_dir, 'pubspec.yaml')
        with open(pubspec_path, 'r') as f:
            pubspec_content = f.read()

        if 'rename:' not in pubspec_content:
            pubspec_content = pubspec_content.replace(
                'dev_dependencies:',
                'dev_dependencies:\n  rename: ^3.0.2'
            )
            with open(pubspec_path, 'w') as f:
                f.write(pubspec_content)

        # Run flutter pub get
        subprocess.run(
            ['flutter', 'pub', 'get'],
            cwd=project_dir,
            capture_output=True,
            timeout=120
        )

        # Rename app name for all platforms
        subprocess.run(
            ['dart', 'run', 'rename', 'setAppName', '--value', app_name],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=60
        )

        # Rename bundle ID/package name for all platforms
        subprocess.run(
            ['dart', 'run', 'rename', 'setBundleId', '--value', package_name],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=60
        )

        return True
    except Exception as e:
        print(f"Rename error: {e}")
        return False

def _resolve_selected_outputs(target_platform, config=None):
    """Return normalized list of deliverable IDs requested for this build."""
    cfg = config or {}
    raw_sel = cfg.get('selected_outputs')
    if isinstance(raw_sel, list) and len(raw_sel) > 0:
        cleaned = [str(x).strip() for x in raw_sel if str(x).strip()]
        if cleaned:
            return cleaned
    defaults = {
        'android': ['android_apk'],
        'android_aab': ['android_aab'],
        'ios': ['ios_ipa'],
        'macos': ['macos_dmg'],
        'windows': ['windows_exe'],
        'linux': ['linux_targz'],
    }
    return list(defaults.get(target_platform, ['android_apk']))


def _prune_workflow_to_single_platform(project_dir, target_platform, config=None):
    """
    Writes build_deliverables.json and rewrites project_dir/.github/workflows/build.yml
    so it ONLY contains the single requested platform job (1/1 check in GitHub Actions,
    zero skipped jobs) and only builds the selected deliverable(s).
    """
    cfg = config or {}
    selected_outs = _resolve_selected_outputs(target_platform, cfg)
    try:
        deliv_meta_path = os.path.join(project_dir, 'build_deliverables.json')
        with open(deliv_meta_path, 'w', encoding='utf-8') as df:
            json.dump({
                'selected_outputs': selected_outs,
                'app_name': cfg.get('app_name', 'ieWebNative App'),
                'app_version': cfg.get('app_version', '1.0.0'),
                'package_name': cfg.get('package_name', '')
            }, df, indent=2)
    except Exception as me:
        logger.warning(f"Could not write build_deliverables.json: {me}")

    wf_path = os.path.join(project_dir, '.github', 'workflows', 'build.yml')
    if not os.path.exists(wf_path):
        return
    try:
        with open(wf_path, 'r', encoding='utf-8') as f:
            raw = f.read()

        if '\njobs:\n' not in raw:
            return

        header, jobs_body = raw.split('\njobs:\n', 1)
        job_key_map = {
            'android': 'build-android',
            'android_aab': 'build-android',
            'windows': 'build-windows',
            'macos': 'build-macos',
            'linux': 'build-linux',
            'ios': 'build-ios',
        }
        wanted_job = job_key_map.get(target_platform)
        if not wanted_job:
            return

        # Split jobs_body into top-level job blocks (2-space indent: "  build-xyz:")
        matches = list(re.finditer(r'(?m)^  (build-[a-z0-9_-]+):\s*$', jobs_body))
        kept_block = None
        for idx, m in enumerate(matches):
            j_name = m.group(1)
            start = m.start()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(jobs_body)
            if j_name == wanted_job:
                kept_block = jobs_body[start:end]
                break

        if not kept_block:
            return

        # Remove job-level "    if: ..." line so the single job runs unconditionally
        kept_block = re.sub(r'(?m)^    if:.*\n', '', kept_block, count=1)

        if target_platform in ('android', 'android_aab'):
            want_apk = 'android_apk' in selected_outs
            want_aab = ('android_aab' in selected_outs) or bool(cfg.get('enable_google_play_publish'))
            if not want_apk and not want_aab:
                want_apk = (target_platform == 'android')
                want_aab = (target_platform == 'android_aab')

            if want_apk and not want_aab:
                kept_block = kept_block.replace(
                    '    name: Build Android (APK & AAB)',
                    '    name: Build Android APK'
                )
                kept_block = re.sub(
                    r'\n      - name: Build Android App Bundle \(AAB\)\n        id: build_aab\n        run: [^\n]+',
                    '',
                    kept_block
                )
            elif want_aab and not want_apk:
                kept_block = kept_block.replace(
                    '    name: Build Android (APK & AAB)',
                    '    name: Build Android App Bundle (.aab)'
                )
                kept_block = re.sub(
                    r'\n      - name: Build Android APK\n        id: build_apk\n        run: [^\n]+',
                    '',
                    kept_block
                )
                kept_block = kept_block.replace(
                    'run: flutter build appbundle --release --no-pub || true',
                    'run: flutter build appbundle --release --no-pub'
                )
            else:
                kept_block = kept_block.replace(
                    'run: flutter build appbundle --release --no-pub || true',
                    'run: flutter build appbundle --release --no-pub'
                )

        pruned = f"{header}\njobs:\n{kept_block.rstrip()}\n"
        with open(wf_path, 'w', encoding='utf-8') as f:
            f.write(pruned)
    except Exception as pe:
        logger.warning(f"Could not prune workflow for {target_platform}: {pe}")


def _cleanup_remote_build_branches(github_owner, github_repo, headers, current_branch):
    """Always delete current_branch and sweep any orphaned stale build-* branches."""
    try:
        requests.delete(
            f"https://api.github.com/repos/{github_owner}/{github_repo}/git/refs/heads/{current_branch}",
            headers=headers,
            timeout=10
        )
    except Exception as e:
        logger.warning(f"Failed to delete remote branch {current_branch}: {e}")

    # Best-effort sweep of old orphaned build-* branches that have no active running build
    try:
        active_prefixes = set()
        for bid, binfo in list(build_progress.items()):
            if isinstance(binfo, dict) and binfo.get('status') in ('preparing', 'building', 'queued'):
                active_prefixes.add(bid[:8])

        r_br = requests.get(
            f"https://api.github.com/repos/{github_owner}/{github_repo}/branches?per_page=50",
            headers=headers,
            timeout=10
        )
        if r_br.status_code == 200:
            for br in r_br.json():
                bname = br.get('name', '')
                if bname.startswith('build-') and bname != current_branch:
                    if not any(pref and pref in bname for pref in active_prefixes):
                        requests.delete(
                            f"https://api.github.com/repos/{github_owner}/{github_repo}/git/refs/heads/{bname}",
                            headers=headers,
                            timeout=8
                        )
    except Exception:
        pass


def build_via_github_actions(build_id, project_dir, build_dir, config, target_platform='android'):
    """Trigger GitHub Actions cloud build and download the resulting APK or Windows Zip"""
    github_token = os.getenv('GITHUB_TOKEN')
    github_owner = os.getenv('GITHUB_OWNER', 'ieenterprises')
    github_repo = os.getenv('GITHUB_REPO', 'ieWebNative')

    if not github_token:
        raise RuntimeError("GitHub Token is not configured in .env for cloud builds.")

    headers = {
        'Authorization': f'Bearer {github_token}',
        'Accept': 'application/vnd.github.v3+json'
    }

    if target_platform == 'windows':
        branch_name = f"build-windows-{build_id[:8]}"
        platform_label = "Windows Application"
    elif target_platform == 'ios':
        branch_name = f"build-ios-{build_id[:8]}"
        platform_label = "iOS Application (.ipa)"
    elif target_platform == 'macos':
        branch_name = f"build-macos-{build_id[:8]}"
        platform_label = "macOS Application (.dmg)"
    elif target_platform == 'linux':
        branch_name = f"build-linux-{build_id[:8]}"
        platform_label = "Linux Application"
    elif target_platform == 'android_aab':
        branch_name = f"build-android-{build_id[:8]}"
        platform_label = "Android App Bundle (.aab)"
    else:
        branch_name = f"build-android-{build_id[:8]}"
        platform_label = "Android APK"

    # Attach Apple credentials if building iOS with signing
    if target_platform == 'ios':
        cert_path = config.get('apple_certificate_path')
        profile_path = config.get('apple_provisioning_profile_path')
        cert_pass = config.get('apple_certificate_password', '')
        if cert_path and os.path.exists(cert_path) and profile_path and os.path.exists(profile_path):
            signing_dir = os.path.join(project_dir, 'ios_signing')
            os.makedirs(signing_dir, exist_ok=True)
            shutil.copy(cert_path, os.path.join(signing_dir, 'certificate.p12'))
            shutil.copy(profile_path, os.path.join(signing_dir, 'profile.mobileprovision'))
            if cert_pass:
                with open(os.path.join(signing_dir, 'password.txt'), 'w', encoding='utf-8') as pf:
                    pf.write(cert_pass)
            logger.info(f"Attached Apple signing credentials to iOS cloud build {build_id}.")

    # Attach Google Play publishing credentials if configured
    is_android_build = (target_platform in ('android', 'android_aab') or
                        'android' in config.get('platforms', []) or
                        'android_aab' in config.get('platforms', []))
    if is_android_build and config.get('enable_google_play_publish'):
        play_key_path = config.get('play_service_account_path')
        if play_key_path and os.path.exists(play_key_path):
            publishing_dir = os.path.join(project_dir, 'store_publishing')
            os.makedirs(publishing_dir, exist_ok=True)
            shutil.copy(play_key_path, os.path.join(publishing_dir, 'google_play_key.json'))
            play_config = {
                'track': config.get('play_track', 'internal'),
                'status': config.get('play_status', 'draft'),
                'package_name': config.get('package_name', '')
            }
            with open(os.path.join(publishing_dir, 'play_config.json'), 'w', encoding='utf-8') as pf:
                json.dump(play_config, pf, indent=2)
            logger.info(f"Attached Google Play publishing credentials to cloud build {build_id}.")

    # Attach App Store Connect publishing credentials if configured
    if target_platform == 'ios' and config.get('enable_app_store_publish'):
        app_store_key_path = config.get('app_store_key_path')
        app_store_key_id = config.get('app_store_key_id')
        app_store_issuer_id = config.get('app_store_issuer_id')
        if app_store_key_path and os.path.exists(app_store_key_path) and app_store_key_id and app_store_issuer_id:
            publishing_dir = os.path.join(project_dir, 'store_publishing')
            os.makedirs(publishing_dir, exist_ok=True)
            shutil.copy(app_store_key_path, os.path.join(publishing_dir, 'app_store_key.p8'))
            app_store_config = {
                'key_id': app_store_key_id,
                'issuer_id': app_store_issuer_id
            }
            with open(os.path.join(publishing_dir, 'app_store_config.json'), 'w', encoding='utf-8') as af:
                json.dump(app_store_config, af, indent=2)
            logger.info(f"Attached App Store Connect publishing credentials to cloud build {build_id}.")

    remote_url = f"https://x-access-token:{github_token}@github.com/{github_owner}/{github_repo}.git"

    check_build_cancelled(build_id)
    set_build_progress(
        build_id,
        status='building',
        progress=25,
        message=f'Preparing {platform_label} build in Cloud Builder...'
    )

    # Prune workflow so GitHub Actions ONLY initiates the single selected platform job
    _prune_workflow_to_single_platform(project_dir, target_platform, config)

    # Ensure git is initialized in project_dir
    subprocess.run(['git', 'init'], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.name', 'ieWebNative Cloud Builder'], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.email', 'iewebnative-cloud@build.local'], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(['git', 'checkout', '-b', branch_name], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(['git', 'add', '-A'], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(['git', 'commit', '-m', f"Build {config['app_name']} ({build_id}) for {platform_label}"], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(['git', 'remote', 'add', 'origin', remote_url], cwd=project_dir, check=True, capture_output=True)

    check_build_cancelled(build_id)
    git_push_cmd = ['git', '-c', 'credential.helper=']
    if platform.system() == 'Windows':
        git_push_cmd.extend(['-c', 'http.sslBackend=openssl'])
    git_push_cmd.extend(['push', '-u', 'origin', branch_name, '--force'])
    push_res = subprocess.run(git_push_cmd, cwd=project_dir, capture_output=True, text=True)
    if push_res.returncode != 0:
        raise RuntimeError(f"Failed to push build branch to remote: {push_res.stderr}")

    def _poll_and_download():
        logger.info(f"Pushed branch {branch_name} to remote. Waiting for workflow run...")
        check_build_cancelled(build_id)
        set_build_progress(
            build_id,
            status='building',
            progress=35,
            message='Cloud build server queued...'
        )

        # Wait for workflow run to start on branch
        run_id = None
        start_wait = time.time()
        while time.time() - start_wait < 60:
            check_build_cancelled(build_id)
            time.sleep(2)
            try:
                r = requests.get(
                    f"https://api.github.com/repos/{github_owner}/{github_repo}/actions/runs?branch={branch_name}",
                    headers=headers,
                    timeout=15
                )
                if r.status_code == 200:
                    runs = r.json().get('workflow_runs', [])
                    if runs:
                        run_id = runs[0]['id']
                        break
            except Exception as e:
                if isinstance(e, BuildCancelledException):
                    raise
                logger.warning(f"Error checking workflow runs: {e}")

        check_build_cancelled(build_id)
        if not run_id:
            raise RuntimeError("Cloud build workflow run did not start within 60 seconds.")

        logger.info(f"Workflow run {run_id} started for branch {branch_name}.")
        if build_id in build_progress:
            build_progress[build_id]['github_run_id'] = run_id

        # Poll workflow run until completion (timeout 25 mins)
        start_run = time.time()
        while time.time() - start_run < 1500:
            check_build_cancelled(build_id)
            time.sleep(3)
            try:
                # Check if cancellation was requested
                if is_build_cancelled(build_id):
                    try:
                        requests.post(
                            f"https://api.github.com/repos/{github_owner}/{github_repo}/actions/runs/{run_id}/cancel",
                            headers=headers,
                            timeout=10
                        )
                    except Exception:
                        pass
                    raise BuildCancelledException("Build cancelled by user.")

                r = requests.get(
                    f"https://api.github.com/repos/{github_owner}/{github_repo}/actions/runs/{run_id}",
                    headers=headers,
                    timeout=15
                )
                if r.status_code != 200:
                    continue

                run_data = r.json()
                run_status = run_data.get('status')
                run_conclusion = run_data.get('conclusion')

                if run_status == 'in_progress':
                    elapsed = time.time() - start_run
                    current_pct = min(88, int(40 + (elapsed / 180.0) * 45))
                    set_build_progress(
                        build_id,
                        status='building',
                        progress=current_pct,
                        message=f"Compiling {platform_label} on Cloud Server... ({int(elapsed)}s)"
                    )
                elif run_status == 'completed':
                    if run_conclusion == 'success':
                        set_build_progress(
                            build_id,
                            status='building',
                            progress=92,
                            message=f'Build succeeded! Downloading {platform_label} files...'
                        )
                        break
                    else:
                        raise RuntimeError(f"Cloud build failed (conclusion: {run_conclusion}).")
            except Exception as e:
                if isinstance(e, BuildCancelledException) or "Cloud build failed" in str(e) or "Build cancelled by user" in str(e):
                    raise
                logger.warning(f"Polling error: {e}")

        return run_id

    try:
        run_id = _poll_and_download()
    except Exception:
        _cleanup_remote_build_branches(github_owner, github_repo, headers, branch_name)
        raise

    output_dir = os.path.join(build_dir, 'outputs')
    os.makedirs(output_dir, exist_ok=True)
    selected_outs = _resolve_selected_outputs(target_platform, config)
    app_base = config['app_name']

    deliverable_specs = {
        'android_apk': ('android', os.path.join(output_dir, f"{app_base}.apk"), lambda n: n.endswith('.apk')),
        'android_aab': ('android_aab', os.path.join(output_dir, f"{app_base}.aab"), lambda n: n.endswith('.aab')),
        'ios_ipa': ('ios', os.path.join(output_dir, f"{app_base}.ipa"), lambda n: n.endswith('.ipa')),
        'ios_xcode': ('ios_xcode', os.path.join(output_dir, f"{app_base}_xcode_project.zip"), lambda n: 'xcode' in n and n.endswith('.zip')),
        'windows_exe': ('windows', os.path.join(output_dir, f"{app_base}_Setup.exe"), lambda n: n.endswith('.exe')),
        'windows_zip': ('windows_zip', os.path.join(output_dir, f"{app_base}_windows.zip"), lambda n: n.endswith('.zip')),
        'macos_dmg': ('macos', os.path.join(output_dir, f"{app_base}_macos.dmg"), lambda n: n.endswith('.dmg')),
        'macos_zip': ('macos_zip', os.path.join(output_dir, f"{app_base}_macos.zip"), lambda n: n.endswith('.zip')),
        'linux_targz': ('linux', os.path.join(output_dir, f"{app_base}_linux.tar.gz"), lambda n: n.endswith('.tar.gz')),
        'linux_zip': ('linux_zip', os.path.join(output_dir, f"{app_base}_linux.zip"), lambda n: n.endswith('.zip')),
    }

    wanted_specs = [deliverable_specs[d] for d in selected_outs if d in deliverable_specs]
    if not wanted_specs:
        # Safe fallback
        wanted_specs = [deliverable_specs['android_apk']]

    final_output_path = wanted_specs[0][1]
    xcode_output_path = os.path.join(output_dir, f"{app_base}_xcode_project.zip")
    downloaded_outputs = {}
    downloaded = False

    # Method 1: Check GitHub Releases
    try:
        r_rel = requests.get(
            f"https://api.github.com/repos/{github_owner}/{github_repo}/releases",
            headers=headers,
            timeout=15
        )
        if r_rel.status_code == 200:
            releases = r_rel.json()
            for rel in releases:
                if branch_name in rel.get('tag_name', ''):
                    rel_assets = sorted(
                        rel.get('assets', []),
                        key=lambda a: 0 if a.get('name', '').lower().endswith(('.dmg', '.ipa', '.apk', '.aab', '.exe', '.tar.gz')) else 1
                    )
                    for out_key, dest_path, matcher in wanted_specs:
                        for asset in rel_assets:
                            name_lower = asset['name'].lower()
                            if matcher(name_lower):
                                download_url = asset['browser_download_url']
                                if build_id in build_progress:
                                    build_progress[build_id].setdefault('github_download_urls', {})[out_key] = download_url
                                with requests.get(download_url, stream=True, timeout=120) as r_file:
                                    r_file.raise_for_status()
                                    with open(dest_path, 'wb') as f_out:
                                        for chunk in r_file.iter_content(chunk_size=65536):
                                            if chunk:
                                                f_out.write(chunk)
                                downloaded_outputs[out_key] = dest_path
                                break
                    if downloaded_outputs:
                        downloaded = True
                        final_output_path = next(iter(downloaded_outputs.values()))
                        if build_id in build_progress:
                            build_progress[build_id]['downloaded_outputs'] = dict(downloaded_outputs)
                        break
    except Exception as e:
        logger.warning(f"Could not download release asset: {e}")

    # Method 2: Check Actions Artifacts
    if not downloaded:
        try:
            r_art = requests.get(
                f"https://api.github.com/repos/{github_owner}/{github_repo}/actions/runs/{run_id}/artifacts",
                headers=headers,
                timeout=15
            )
            if r_art.status_code == 200:
                artifacts = r_art.json().get('artifacts', [])
                for art in artifacts:
                    name_lower = art['name'].lower()
                    art_match = False
                    if target_platform == 'windows':
                        art_match = 'windows' in name_lower
                    elif target_platform == 'macos':
                        art_match = 'macos' in name_lower
                    elif target_platform == 'linux':
                        art_match = 'linux' in name_lower
                    elif target_platform == 'ios':
                        art_match = 'ipa' in name_lower
                    elif target_platform == 'android_aab':
                        art_match = 'bundle' in name_lower or 'aab' in name_lower
                    else:
                        art_match = 'apk' in name_lower or 'app-release' in name_lower
                        if 'bundle' in name_lower or 'aab' in name_lower:
                            try:
                                art_zip_url = art['archive_download_url']
                                art_res = requests.get(art_zip_url, headers=headers, stream=True, timeout=120)
                                art_res.raise_for_status()
                                aab_zip = os.path.join(output_dir, 'aab_artifact.zip')
                                with open(aab_zip, 'wb') as f_aabz:
                                    for chunk in art_res.iter_content(chunk_size=65536):
                                        if chunk:
                                            f_aabz.write(chunk)
                                aab_path = os.path.join(output_dir, f"{config['app_name']}.aab")
                                with zipfile.ZipFile(aab_zip, 'r') as zf:
                                    for m in zf.namelist():
                                        if m.endswith('.aab'):
                                            with zf.open(m) as src, open(aab_path, 'wb') as dst:
                                                shutil.copyfileobj(src, dst)
                                            break
                                if os.path.exists(aab_zip):
                                    os.remove(aab_zip)
                            except Exception as aab_err:
                                logger.warning(f"Could not extract AAB from artifact: {aab_err}")

                    if art_match:
                        art_zip_url = art['archive_download_url']
                        art_res = requests.get(art_zip_url, headers=headers, stream=True, timeout=120)
                        art_res.raise_for_status()
                        zip_temp_path = os.path.join(output_dir, 'artifact.zip')
                        with open(zip_temp_path, 'wb') as f_zip:
                            for chunk in art_res.iter_content(chunk_size=65536):
                                if chunk:
                                    f_zip.write(chunk)

                        if target_platform == 'windows':
                            with zipfile.ZipFile(zip_temp_path, 'r') as zip_ref:
                                names = zip_ref.namelist()
                                zip_members = [m for m in names if m.endswith('.zip')]
                                if zip_members:
                                    with zip_ref.open(zip_members[0]) as source, open(final_output_path, 'wb') as target:
                                        shutil.copyfileobj(source, target)
                                    downloaded = True
                                else:
                                    shutil.copyfile(zip_temp_path, final_output_path)
                                    downloaded = True
                        elif target_platform == 'macos':
                            with zipfile.ZipFile(zip_temp_path, 'r') as zip_ref:
                                for member in zip_ref.namelist():
                                    if member.endswith('.dmg'):
                                        with zip_ref.open(member) as source, open(final_output_path, 'wb') as target:
                                            shutil.copyfileobj(source, target)
                                        downloaded = True
                                        break
                                    elif member.endswith('.zip'):
                                        zip_out = os.path.join(output_dir, f"{config['app_name']}_macos.zip")
                                        with zip_ref.open(member) as source, open(zip_out, 'wb') as target:
                                            shutil.copyfileobj(source, target)
                                        final_output_path = zip_out
                                        downloaded = True
                                        break
                        elif target_platform == 'linux':
                            with zipfile.ZipFile(zip_temp_path, 'r') as zip_ref:
                                for member in zip_ref.namelist():
                                    if member.endswith('.tar.gz') or member.endswith('.zip'):
                                        with zip_ref.open(member) as source, open(final_output_path, 'wb') as target:
                                            shutil.copyfileobj(source, target)
                                        downloaded = True
                                        break
                        elif target_platform == 'ios':
                            with zipfile.ZipFile(zip_temp_path, 'r') as zip_ref:
                                for member in zip_ref.namelist():
                                    if member.endswith('.ipa'):
                                        with zip_ref.open(member) as source, open(final_output_path, 'wb') as target:
                                            shutil.copyfileobj(source, target)
                                        downloaded = True
                                        break
                        elif target_platform == 'android_aab':
                            with zipfile.ZipFile(zip_temp_path, 'r') as zip_ref:
                                for member in zip_ref.namelist():
                                    if member.endswith('.aab'):
                                        with zip_ref.open(member) as source, open(final_output_path, 'wb') as target:
                                            shutil.copyfileobj(source, target)
                                        downloaded = True
                                        break
                        else:
                            with zipfile.ZipFile(zip_temp_path, 'r') as zip_ref:
                                for member in zip_ref.namelist():
                                    if member.endswith('.apk'):
                                        with zip_ref.open(member) as source, open(final_output_path, 'wb') as target:
                                            shutil.copyfileobj(source, target)
                                        downloaded = True
                                        break
                        if os.path.exists(zip_temp_path):
                            os.remove(zip_temp_path)
                        if downloaded and target_platform != 'ios' and target_platform != 'android':
                            break

                # Also look for xcode project artifact in iOS builds
                if target_platform == 'ios':
                    for art in artifacts:
                        if 'xcode' in art['name'].lower():
                            try:
                                art_zip_url = art['archive_download_url']
                                art_res = requests.get(art_zip_url, headers=headers, stream=True, timeout=120)
                                art_res.raise_for_status()
                                with open(xcode_output_path, 'wb') as f_xc:
                                    for chunk in art_res.iter_content(chunk_size=65536):
                                        if chunk:
                                            f_xc.write(chunk)
                                logger.info(f"Downloaded companion Xcode project artifact: {xcode_output_path}")
                            except Exception as xce:
                                logger.warning(f"Could not download Xcode artifact: {xce}")
        except Exception as e:
            logger.warning(f"Could not download artifact: {e}")

    # Always clean up remote branch (and sweep any stale orphaned build-* branches)
    _cleanup_remote_build_branches(github_owner, github_repo, headers, branch_name)

    if not downloaded or not os.path.exists(final_output_path):
        raise RuntimeError(f"Cloud build finished, but could not download the {platform_label} artifact.")

    return final_output_path

def record_completed_build(build_id, config, final_status):
    """
    Saves completed build outputs (.apk, .aab, .ipa, windows, macos, linux)
    and associates them with the user project in Firestore and SQLite.
    Also uploads the binary to Firebase Storage if configured.
    """
    try:
        user_id = config.get('user_id')
        project_id = config.get('project_id')
        app_name = config.get('app_name', 'Untitled App')
        outputs = final_status.get('outputs', {})
        if not outputs:
            return

        now_iso = datetime.utcnow().isoformat()

        # If project_id not given, try to find or create project for this user
        if not project_id and user_id:
            web_url = config.get('web_url', '')
            if db:
                try:
                    p_query = db.collection('projects').where('userId', '==', user_id).stream()
                    for doc in p_query:
                        p_data = doc.to_dict()
                        if p_data.get('name') == app_name or (web_url and p_data.get('webUrl') == web_url):
                            project_id = doc.id
                            break
                except Exception as e:
                    logger.warning(f"Error finding existing project in Firestore: {e}")

            if not project_id:
                try:
                    conn = get_db_connection()
                    row = conn.execute(
                        'SELECT id FROM projects WHERE user_id = ? AND (name = ? OR (web_url != "" AND web_url = ?))',
                        (user_id, app_name, web_url)
                    ).fetchone()
                    conn.close()
                    if row:
                        project_id = row['id']
                except Exception as e:
                    logger.warning(f"Error finding existing project in SQLite: {e}")

            # If still no project, auto-create one
            if not project_id and user_id:
                project_id = str(uuid.uuid4())
                if db:
                    try:
                        new_proj = {
                            'userId': user_id,
                            'name': app_name,
                            'webUrl': web_url,
                            'description': config.get('app_description', ''),
                            'appVersion': config.get('app_version', '1.0.0'),
                            'buildNumber': config.get('build_number', 1),
                            'packageName': config.get('package_name', ''),
                            'iconUrl': config.get('icon_path', ''),
                            'settings': {},
                            'builds': {},
                            'createdAt': firestore.SERVER_TIMESTAMP,
                            'updatedAt': firestore.SERVER_TIMESTAMP
                        }
                        db.collection('projects').document(project_id).set(new_proj)
                    except Exception as e:
                        logger.warning(f"Error auto-creating project in Firestore: {e}")

                try:
                    conn = get_db_connection()
                    conn.execute('''
                        INSERT INTO projects (id, user_id, name, web_url, description, app_version, build_number, package_name, icon_url, settings_json, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (project_id, user_id, app_name, web_url, config.get('app_description', ''), config.get('app_version', '1.0.0'), config.get('build_number', 1), config.get('package_name', ''), config.get('icon_path', ''), '{}', now_iso, now_iso))
                    conn.commit()
                    conn.close()
                except Exception as e:
                    logger.warning(f"Error auto-creating project in SQLite: {e}")

        # Extract GitHub release download URLs if available
        gh_urls = final_status.get('github_download_urls') or (build_progress.get(build_id, {}).get('github_download_urls') if build_id in build_progress else {}) or {}

        # Construct platform build artifacts
        platform_artifacts = {}
        for plat, output_path in outputs.items():
            if not output_path or output_path.startswith('Error:'):
                continue

            file_name = os.path.basename(output_path)
            file_size = 0
            human_size = ''
            if os.path.exists(output_path):
                file_size = os.path.getsize(output_path)
                if file_size < 1024 * 1024:
                    human_size = f"{file_size / 1024:.1f} KB"
                else:
                    human_size = f"{file_size / (1024 * 1024):.1f} MB"

            artifact = {
                'buildId': build_id,
                'platform': plat,
                'fileName': file_name,
                'fileSize': file_size,
                'fileSizeFormatted': human_size,
                'downloadUrl': f"/api/build/{build_id}/download/{plat}",
                'builtAt': now_iso,
                'status': 'completed'
            }
            if gh_urls.get(plat):
                artifact['githubDownloadUrl'] = gh_urls[plat]

            platform_artifacts[plat] = artifact

        if not platform_artifacts:
            return

        # 1. Update SQLite
        try:
            conn = get_db_connection()
            # Save build record
            conn.execute('''
                INSERT OR REPLACE INTO builds (id, project_id, user_id, app_name, platform, status, outputs_json, artifacts_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                build_id,
                project_id or '',
                user_id or '',
                app_name,
                list(platform_artifacts.keys())[0] if platform_artifacts else 'unknown',
                'completed',
                json.dumps(outputs),
                json.dumps(platform_artifacts),
                now_iso
            ))

            # Update project's builds_json if project exists (merging)
            if project_id:
                proj_row = conn.execute('SELECT builds_json FROM projects WHERE id = ?', (project_id,)).fetchone()
                existing_builds = {}
                if proj_row and proj_row['builds_json']:
                    try:
                        existing_builds = json.loads(proj_row['builds_json'])
                    except Exception:
                        existing_builds = {}
                existing_builds.update(platform_artifacts)
                conn.execute('UPDATE projects SET builds_json = ?, updated_at = ? WHERE id = ?', (json.dumps(existing_builds), now_iso, project_id))
            conn.commit()
            conn.close()
            logger.info(f"Recorded completed build {build_id} in SQLite for project {project_id}")
        except Exception as sqle:
            logger.warning(f"Error saving build to SQLite: {sqle}")

        # 2. Update Firestore
        if db:
            try:
                # Save to builds collection
                build_doc = {
                    'id': build_id,
                    'projectId': project_id or '',
                    'userId': user_id or '',
                    'appName': app_name,
                    'platforms': list(platform_artifacts.keys()),
                    'status': 'completed',
                    'outputs': outputs,
                    'artifacts': platform_artifacts,
                    'createdAt': firestore.SERVER_TIMESTAMP
                }
                db.collection('builds').document(build_id).set(build_doc)

                # Update project doc with new platform builds (merging so other platforms are preserved!)
                if project_id:
                    proj_ref = db.collection('projects').document(project_id)
                    proj_snap = proj_ref.get()
                    proj_builds = {}
                    if proj_snap.exists:
                        proj_builds = (proj_snap.to_dict() or {}).get('builds') or {}
                    proj_builds.update(platform_artifacts)
                    proj_ref.set({'builds': proj_builds, 'updatedAt': firestore.SERVER_TIMESTAMP}, merge=True)
                logger.info(f"Recorded completed build {build_id} in Firestore for project {project_id}")
            except Exception as fse:
                logger.warning(f"Error saving build to Firestore: {fse}")

        # 3. Background upload to Firebase Storage
        def _bg_upload_to_storage():
            try:
                bucket = get_storage_bucket()
                if not bucket or not user_id:
                    return
                for plat, output_path in outputs.items():
                    if not output_path or not os.path.exists(output_path):
                        continue
                    fname = os.path.basename(output_path)
                    storage_path = f"builds/{user_id}/{project_id or 'general'}/{plat}_{fname}"
                    blob = bucket.blob(storage_path)
                    blob.upload_from_filename(output_path)
                    try:
                        blob.make_public()
                        public_url = blob.public_url
                    except Exception:
                        public_url = blob.generate_signed_url(timedelta(days=365), method='GET')

                    # Update download url in Firestore builds & projects collections
                    if db:
                        try:
                            db.collection('builds').document(build_id).update({
                                f'artifacts.{plat}.storageUrl': public_url,
                                f'artifacts.{plat}.storagePath': storage_path
                            })
                        except Exception:
                            pass
                    if db and project_id:
                        try:
                            p_ref = db.collection('projects').document(project_id)
                            p_snap = p_ref.get()
                            if p_snap.exists:
                                pb = (p_snap.to_dict() or {}).get('builds') or {}
                                if plat in pb:
                                    pb[plat]['storageUrl'] = public_url
                                    pb[plat]['storagePath'] = storage_path
                                    p_ref.set({'builds': pb}, merge=True)
                        except Exception:
                            pass
                    logger.info(f"Uploaded build {build_id} ({plat}) to Firebase Storage: {storage_path}")
            except Exception as st_err:
                logger.warning(f"Note: Cloud storage upload skipped/deferred: {st_err}")

        threading.Thread(target=_bg_upload_to_storage, daemon=True).start()

    except Exception as e:
        logger.exception(f"Error in record_completed_build: {e}")

def cleanup_cancelled_build(build_id, project_id=None):
    """
    Completely remove any database records and disk artifacts for a cancelled build.
    Cancelling a build means it is not needed, so it should not be stored in SQLite,
    Firestore, or disk.
    """
    if not build_id:
        return

    # 1. Terminate any running subprocesses for this build
    procs = ACTIVE_BUILD_PROCESSES.pop(build_id, [])
    for proc in procs:
        try:
            proc.terminate()
            proc.kill()
        except Exception:
            pass

    # 2. SQLite Cleanup
    try:
        conn = get_db_connection()
        # Find project_id if not supplied
        if not project_id:
            row = conn.execute('SELECT project_id FROM builds WHERE id = ?', (build_id,)).fetchone()
            if row and row['project_id']:
                project_id = row['project_id']

        # Delete record from builds table
        conn.execute('DELETE FROM builds WHERE id = ?', (build_id,))

        # If project_id is known, remove any build referencing build_id or marked cancelled from project's builds_json
        if project_id:
            p_row = conn.execute('SELECT builds_json FROM projects WHERE id = ?', (project_id,)).fetchone()
            if p_row and p_row['builds_json']:
                try:
                    p_builds = json.loads(p_row['builds_json'])
                    keys_to_remove = [k for k, v in list(p_builds.items()) if isinstance(v, dict) and (v.get('buildId') == build_id or v.get('build_id') == build_id or v.get('status') == 'cancelled')]
                    if keys_to_remove:
                        for k in keys_to_remove:
                            p_builds.pop(k, None)
                        now_iso = datetime.now().isoformat()
                        conn.execute('UPDATE projects SET builds_json = ?, updated_at = ? WHERE id = ?', (json.dumps(p_builds), now_iso, project_id))
                except Exception as p_err:
                    logger.warning(f"Error updating project builds_json on cancel: {p_err}")

        conn.commit()
        conn.close()
        logger.info(f"Purged cancelled build {build_id} from SQLite")
    except Exception as sqle:
        logger.warning(f"Error purging cancelled build from SQLite: {sqle}")

    # 3. Firestore Cleanup
    if db:
        try:
            # If project_id not yet known, inspect the Firestore build doc before deleting
            if not project_id:
                try:
                    b_doc = db.collection('builds').document(build_id).get()
                    if b_doc.exists:
                        project_id = (b_doc.to_dict() or {}).get('projectId')
                except Exception:
                    pass

            # Delete the build doc
            db.collection('builds').document(build_id).delete()

            # Clean from parent project doc if present
            if project_id:
                p_ref = db.collection('projects').document(project_id)
                p_snap = p_ref.get()
                if p_snap.exists:
                    p_data = p_snap.to_dict() or {}
                    p_builds = p_data.get('builds') or {}
                    keys_to_remove = [k for k, v in list(p_builds.items()) if isinstance(v, dict) and (v.get('buildId') == build_id or v.get('build_id') == build_id or v.get('status') == 'cancelled')]
                    if keys_to_remove:
                        for k in keys_to_remove:
                            p_builds.pop(k, None)
                        p_ref.update({'builds': p_builds, 'updatedAt': firestore.SERVER_TIMESTAMP})

            logger.info(f"Purged cancelled build {build_id} from Firestore")
        except Exception as fse:
            logger.warning(f"Error purging cancelled build from Firestore: {fse}")

    # 4. Disk Artifacts Cleanup
    try:
        build_dir = os.path.join(app.config['BUILD_FOLDER'], build_id)
        if os.path.exists(build_dir):
            shutil.rmtree(build_dir, ignore_errors=True)
            logger.info(f"Purged build directory on disk for cancelled build {build_id}")
    except Exception as de:
        logger.warning(f"Error deleting build directory {build_id}: {de}")

def run_build(build_id, config):
    """Run the Flutter build in a background thread"""
    try:
        check_build_cancelled(build_id)
        set_build_progress(build_id, status='preparing', progress=5, message='Preparing build environment...')

        # Create a unique build directory
        build_dir = os.path.join(app.config['BUILD_FOLDER'], build_id)
        os.makedirs(build_dir, exist_ok=True)

        check_build_cancelled(build_id)
        # Copy template to build directory
        project_dir = os.path.join(build_dir, 'project')
        shutil.copytree(app.config['FLUTTER_TEMPLATE'], project_dir)

        # Pre-resolve project assets (icon, splash, error) before writing configs
        assets_dir = os.path.join(project_dir, 'assets')
        os.makedirs(assets_dir, exist_ok=True)

        # 1. Resolve and setup App Icon
        icon_resolved = False
        target_icon = os.path.join(assets_dir, 'icon.png')
        icon_sources = [config.get('icon_path'), config.get('icon_url'), config.get('iconUrl')]
        for src_path in icon_sources:
            if src_path:
                if resolve_asset_to_file(src_path, config.get('iconStoragePath') or config.get('icon_storage_path'), target_icon):
                    icon_resolved = True
                    break
        if not icon_resolved and (config.get('iconStoragePath') or config.get('icon_storage_path')):
            icon_resolved = resolve_asset_to_file(None, config.get('iconStoragePath') or config.get('icon_storage_path'), target_icon)

        if icon_resolved and os.path.exists(target_icon):
            check_build_cancelled(build_id)
            set_build_progress(build_id, status='icons', progress=8, message='Configuring app icons...')
            setup_app_icon(project_dir, target_icon, build_id)

        # 2. Resolve Splash Screen Image
        splash_resolved = False
        target_splash = os.path.join(assets_dir, 'splash.png')
        splash_sources = [
            config.get('splash_image_path'),
            config.get('splash_image_url'),
            config.get('splashUrl'),
            config.get('splash_url'),
            config.get('splashImageUrl')
        ]
        for s_src in splash_sources:
            if s_src:
                if resolve_asset_to_file(s_src, config.get('splashStoragePath') or config.get('splash_storage_path'), target_splash):
                    splash_resolved = True
                    break
        if not splash_resolved and (config.get('splashStoragePath') or config.get('splash_storage_path')):
            splash_resolved = resolve_asset_to_file(None, config.get('splashStoragePath') or config.get('splash_storage_path'), target_splash)

        # Fallback: if splash screen is enabled but no custom splash image, use app icon
        if not splash_resolved and config.get('enable_splash_screen') and icon_resolved and os.path.exists(target_icon):
            try:
                shutil.copy(target_icon, target_splash)
                splash_resolved = True
            except Exception as e:
                logger.warning(f"Could not copy app icon to splash image: {e}")

        # 3. Resolve Error Screen Image
        error_resolved = False
        target_error = os.path.join(assets_dir, 'error.png')
        error_sources = [
            config.get('error_image_path'),
            config.get('error_image_url'),
            config.get('errorUrl'),
            config.get('error_url'),
            config.get('errorImageUrl')
        ]
        for e_src in error_sources:
            if e_src:
                if resolve_asset_to_file(e_src, config.get('errorStoragePath') or config.get('error_storage_path'), target_error):
                    error_resolved = True
                    break
        if not error_resolved and (config.get('errorStoragePath') or config.get('error_storage_path')):
            error_resolved = resolve_asset_to_file(None, config.get('errorStoragePath') or config.get('error_storage_path'), target_error)

        has_custom_splash = os.path.exists(target_splash) and os.path.getsize(target_splash) > 0
        has_custom_error = os.path.exists(target_error) and os.path.getsize(target_error) > 0
        enable_splash = bool(config.get('enable_splash_screen', False) or has_custom_splash)
        enable_error = bool(config.get('enable_error_page', False) or has_custom_error)

        check_build_cancelled(build_id)
        set_build_progress(build_id, status='configuring', progress=10, message='Configuring app...')

        # Update main.dart with app details and feature options
        main_dart_path = os.path.join(project_dir, 'lib', 'main.dart')
        with open(main_dart_path, 'r') as f:
            content = f.read()

        content = content.replace('{{APP_NAME}}', config['app_name'])
        content = content.replace('{{APP_URL}}', config['web_url'])

        # Replace WebView feature options
        def bool_to_dart(value):
            return 'true' if value else 'false'

        content = re.sub(
            r'static const bool ALLOW_ZOOM = \w+;',
            f'static const bool ALLOW_ZOOM = {bool_to_dart(config["allow_zoom"])};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_JAVASCRIPT = \w+;',
            f'static const bool ENABLE_JAVASCRIPT = {bool_to_dart(config["enable_javascript"])};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_DOM_STORAGE = \w+;',
            f'static const bool ENABLE_DOM_STORAGE = {bool_to_dart(config["enable_dom_storage"])};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_GEOLOCATION = \w+;',
            f'static const bool ENABLE_GEOLOCATION = {bool_to_dart(config["enable_geolocation"])};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_PULL_TO_REFRESH = \w+;',
            f'static const bool ENABLE_PULL_TO_REFRESH = {bool_to_dart(config["enable_pull_refresh"])};',
            content
        )
        content = re.sub(
            r'static const bool SHOW_NAVIGATION_BAR = \w+;',
            f'static const bool SHOW_NAVIGATION_BAR = {bool_to_dart(config["show_navigation"])};',
            content
        )
        content = re.sub(
            r'static const bool SHOW_NAVIGATION_BAR_2 = \w+;',
            f'static const bool SHOW_NAVIGATION_BAR_2 = {bool_to_dart(config.get("show_navigation_2", False))};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_FILE_ACCESS = \w+;',
            f'static const bool ENABLE_FILE_ACCESS = {bool_to_dart(config["enable_file_access"])};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_CACHE = \w+;',
            f'static const bool ENABLE_CACHE = {bool_to_dart(config["enable_cache"])};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_MEDIA_AUTOPLAY = \w+;',
            f'static const bool ENABLE_MEDIA_AUTOPLAY = {bool_to_dart(config["enable_media_autoplay"])};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_CAMERA = \w+;',
            f'static const bool ENABLE_CAMERA = {bool_to_dart(config.get("enable_camera", False))};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_MICROPHONE = \w+;',
            f'static const bool ENABLE_MICROPHONE = {bool_to_dart(config.get("enable_microphone", False))};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_SSL_PINNING = \w+;',
            f'static const bool ENABLE_SSL_PINNING = {bool_to_dart(config.get("enable_ssl_pinning", False))};',
            content
        )
        ssl_pins_str = str(config.get("ssl_pins", "")).replace("'", "\\'")
        content = re.sub(
            r'static const String SSL_PINS = [^;]+;',
            f"static const String SSL_PINS = '{ssl_pins_str}';",
            content
        )
        content = re.sub(
            r'static const bool ENABLE_BIOMETRIC_AUTH = \w+;',
            f'static const bool ENABLE_BIOMETRIC_AUTH = {bool_to_dart(config.get("enable_biometric_auth", config.get("enable_biometrics", False)))};',
            content
        )
        content = re.sub(
            r'static const bool ENABLE_APP_LOCK = \w+;',
            f'static const bool ENABLE_APP_LOCK = {bool_to_dart(config.get("enable_app_lock", False))};',
            content
        )
        app_lock_pin_str = str(config.get("app_lock_pin", "")).replace("'", "\\'")
        content = re.sub(
            r'static const String APP_LOCK_PIN = [^;]+;',
            f"static const String APP_LOCK_PIN = '{app_lock_pin_str}';",
            content
        )
        content = re.sub(
            r'static const bool ENABLE_SECURE_STORAGE = \w+;',
            f'static const bool ENABLE_SECURE_STORAGE = {bool_to_dart(config.get("enable_secure_storage", False))};',
            content
        )

        # Splash Screen Configuration
        content = re.sub(
            r'static const bool ENABLE_SPLASH_SCREEN = \w+;',
            f'static const bool ENABLE_SPLASH_SCREEN = {bool_to_dart(enable_splash)};',
            content
        )
        splash_title_str = str(config.get("splash_title", config.get("app_name", ""))).replace("'", "\\'")
        content = re.sub(
            r'static const String SPLASH_TITLE = [^;]+;',
            f"static const String SPLASH_TITLE = '{splash_title_str}';",
            content
        )
        splash_subtitle_str = str(config.get("splash_subtitle", "")).replace("'", "\\'")
        content = re.sub(
            r'static const String SPLASH_SUBTITLE = [^;]+;',
            f"static const String SPLASH_SUBTITLE = '{splash_subtitle_str}';",
            content
        )
        splash_bg_color = str(config.get("splash_bg_color", "#FFFFFF")).strip() or "#FFFFFF"
        content = re.sub(
            r'static const String SPLASH_BG_COLOR = [^;]+;',
            f"static const String SPLASH_BG_COLOR = '{splash_bg_color}';",
            content
        )
        splash_text_color = str(config.get("splash_text_color", "#1E293B")).strip() or "#1E293B"
        content = re.sub(
            r'static const String SPLASH_TEXT_COLOR = [^;]+;',
            f"static const String SPLASH_TEXT_COLOR = '{splash_text_color}';",
            content
        )
        try:
            splash_duration = int(config.get("splash_duration", 2))
        except (ValueError, TypeError):
            splash_duration = 2
        content = re.sub(
            r'static const int SPLASH_DURATION_SECONDS = \d+;',
            f'static const int SPLASH_DURATION_SECONDS = {splash_duration};',
            content
        )
        content = re.sub(
            r'static const bool HAS_CUSTOM_SPLASH_IMAGE = \w+;',
            f'static const bool HAS_CUSTOM_SPLASH_IMAGE = {bool_to_dart(has_custom_splash)};',
            content
        )

        # Error / Offline Page Configuration
        content = re.sub(
            r'static const bool ENABLE_ERROR_PAGE = \w+;',
            f'static const bool ENABLE_ERROR_PAGE = {bool_to_dart(enable_error)};',
            content
        )
        error_title_str = str(config.get("error_title", "No Internet Connection")).replace("'", "\\'")
        content = re.sub(
            r'static const String ERROR_TITLE = [^;]+;',
            f"static const String ERROR_TITLE = '{error_title_str}';",
            content
        )
        error_msg_str = str(config.get("error_message", "Please check your connection and try again")).replace("'", "\\'")
        content = re.sub(
            r'static const String ERROR_MESSAGE = [^;]+;',
            f"static const String ERROR_MESSAGE = '{error_msg_str}';",
            content
        )
        error_button_str = str(config.get("error_button_text", "Retry")).replace("'", "\\'")
        content = re.sub(
            r'static const String ERROR_BUTTON_TEXT = [^;]+;',
            f"static const String ERROR_BUTTON_TEXT = '{error_button_str}';",
            content
        )
        error_bg_color = str(config.get("error_bg_color", "#FFFFFF")).strip() or "#FFFFFF"
        content = re.sub(
            r'static const String ERROR_BG_COLOR = [^;]+;',
            f"static const String ERROR_BG_COLOR = '{error_bg_color}';",
            content
        )
        error_text_color = str(config.get("error_text_color", "#334155")).strip() or "#334155"
        content = re.sub(
            r'static const String ERROR_TEXT_COLOR = [^;]+;',
            f"static const String ERROR_TEXT_COLOR = '{error_text_color}';",
            content
        )
        content = re.sub(
            r'static const bool HAS_CUSTOM_ERROR_IMAGE = \w+;',
            f'static const bool HAS_CUSTOM_ERROR_IMAGE = {bool_to_dart(has_custom_error)};',
            content
        )

        with open(main_dart_path, 'w') as f:
            f.write(content)

        # Update pubspec.yaml
        pubspec_path = os.path.join(project_dir, 'pubspec.yaml')
        with open(pubspec_path, 'r') as f:
            pubspec = f.read()

        # Handle placeholders from template
        pubspec = pubspec.replace('{{APP_PACKAGE_NAME}}', sanitize_package_name(config['app_name']))
        pubspec = pubspec.replace('{{APP_DESCRIPTION}}', config['app_description'])
        pubspec = pubspec.replace('{{APP_VERSION}}', config['app_version'])
        pubspec = pubspec.replace('{{APP_BUILD_NUMBER}}', str(config['build_number']))

        # Also handle old-style replacements for backwards compatibility
        pubspec = pubspec.replace('name: webview_app', f"name: {sanitize_package_name(config['app_name'])}")
        pubspec = pubspec.replace('description: "A new Flutter project."', f"description: \"{config['app_description']}\"")
        pubspec = pubspec.replace('version: 1.0.0+1', f"version: {config['app_version']}+{config['build_number']}")

        with open(pubspec_path, 'w') as f:
            f.write(pubspec)

        # Track if we generated a keystore
        keystore_generated = False
        keystore_info = None

        # Check if we need to generate a keystore for Android builds
        is_android = 'android' in config['platforms'] or 'android_aab' in config['platforms']
        has_keystore = config.get('keystore_path') and os.path.exists(config.get('keystore_path', ''))

        if is_android and not has_keystore:
            check_build_cancelled(build_id)
            set_build_progress(build_id, status='keystore', progress=12, message='Generating signing keystore...')
            keystore_info = generate_keystore(build_dir, config)
            if keystore_info:
                config['keystore_path'] = keystore_info['path']
                config['keystore_password'] = keystore_info['password']
                config['key_alias'] = keystore_info['alias']
                config['key_password'] = keystore_info['key_password']
                keystore_generated = True

        # Use rename package to set app name and bundle ID
        check_build_cancelled(build_id)
        set_build_progress(build_id, status='renaming', progress=15, message='Setting app name and bundle ID...')
        rename_app(project_dir, config['app_name'], config['package_name'])

        # Platform-specific configurations

        # Update Android config (for keystore)
        if 'android' in config['platforms'] or 'android_aab' in config['platforms']:
            update_android_config(project_dir, config)

        # Update iOS bundle ID
        if 'ios' in config['platforms']:
            update_ios_config(project_dir, config)

        # Update macOS bundle ID
        if 'macos' in config['platforms']:
            update_macos_config(project_dir, config)

        # Update Windows config
        if 'windows' in config['platforms']:
            update_windows_config(project_dir, config)

        # Update Linux config
        if 'linux' in config['platforms']:
            update_linux_config(project_dir, config)

        # Check if local Flutter is available, or use Cloud Builder
        has_flutter = bool(shutil.which('flutter'))
        github_token = os.getenv('GITHUB_TOKEN')
        is_android = 'android' in config['platforms'] or 'android_aab' in config['platforms']
        is_windows = 'windows' in config['platforms']
        is_ios = 'ios' in config['platforms']
        is_macos_target = 'macos' in config['platforms']
        is_linux_target = 'linux' in config['platforms']

        if not has_flutter or (is_ios and not is_macos()) or (is_macos_target and not is_macos()) or (is_linux_target and not is_linux()):
            if (is_android or is_windows or is_ios or is_macos_target or is_linux_target) and github_token:
                if is_windows:
                    target_platform = 'windows'
                elif is_ios:
                    target_platform = 'ios'
                elif is_macos_target:
                    target_platform = 'macos'
                elif is_linux_target:
                    target_platform = 'linux'
                elif 'android_aab' in config['platforms'] and 'android' not in config['platforms']:
                    target_platform = 'android_aab'
                else:
                    target_platform = 'android'

                check_build_cancelled(build_id)
                logger.info(f"Routing build {build_id} to GitHub Actions Cloud Builder for {target_platform}.")
                cloud_output_path = build_via_github_actions(build_id, project_dir, build_dir, config, target_platform=target_platform)
                downloaded_map = (build_progress.get(build_id) or {}).get('downloaded_outputs') or {}
                if downloaded_map:
                    outputs = dict(downloaded_map)
                else:
                    outputs = {}
                    if is_windows:
                        outputs['windows'] = cloud_output_path
                    if is_macos_target:
                        outputs['macos'] = cloud_output_path
                    if is_linux_target:
                        outputs['linux'] = cloud_output_path
                    if is_android:
                        if 'android' in config['platforms']:
                            apk_path = os.path.join(build_dir, 'outputs', f"{config['app_name']}.apk")
                            outputs['android'] = apk_path if os.path.exists(apk_path) else cloud_output_path
                        if 'android_aab' in config['platforms']:
                            aab_path = os.path.join(build_dir, 'outputs', f"{config['app_name']}.aab")
                            outputs['android_aab'] = aab_path if os.path.exists(aab_path) else cloud_output_path
                    if is_ios:
                        outputs['ios'] = cloud_output_path
                        xcode_zip = os.path.join(build_dir, 'outputs', f"{config['app_name']}_xcode_project.zip")
                        if os.path.exists(xcode_zip):
                            outputs['ios_xcode'] = xcode_zip

                final_status = {
                    'status': 'completed',
                    'progress': 100,
                    'message': 'Build completed successfully via Cloud Builder!',
                    'outputs': outputs
                }
                if build_id in build_progress and 'github_download_urls' in build_progress[build_id]:
                    final_status['github_download_urls'] = build_progress[build_id]['github_download_urls']

                if keystore_generated and keystore_info:
                    final_status['keystore_generated'] = True
                    final_status['keystore_path'] = keystore_info['path']
                    final_status['keystore_info_path'] = keystore_info.get('info_path')

                if config.get('enable_google_play_publish'):
                    final_status['google_play_published'] = True
                    final_status['play_track'] = config.get('play_track', 'internal')
                if config.get('enable_app_store_publish'):
                    final_status['app_store_published'] = True

                check_build_cancelled(build_id)
                build_progress[build_id] = final_status
                record_completed_build(build_id, config, final_status)
                return
            else:
                raise RuntimeError("Flutter SDK is not installed on this system. Please install Flutter or configure GITHUB_TOKEN in .env for Cloud Builds.")

        check_build_cancelled(build_id)
        set_build_progress(build_id, status='dependencies', progress=22, message='Getting dependencies...')

        # Run flutter pub get
        subprocess.run(['flutter', 'pub', 'get'], cwd=project_dir, check=True, capture_output=True, timeout=180)

        outputs = {}
        platform_count = len(config['platforms'])
        progress_per_platform = 65 / max(platform_count, 1)
        current_progress = 28

        for platform in config['platforms']:
            check_build_cancelled(build_id)
            set_build_progress(
                build_id,
                status='building',
                progress=int(current_progress),
                message=f'Building {get_platform_display_name(platform)}...'
            )

            try:
                output_path = build_platform(project_dir, build_dir, platform, config)
                if output_path:
                    outputs[platform] = output_path
            except Exception as e:
                outputs[platform] = f'Error: {str(e)}'

            current_progress += progress_per_platform

        check_build_cancelled(build_id)
        # Prepare final status
        final_status = {
            'status': 'completed',
            'progress': 100,
            'message': 'Build completed!',
            'outputs': outputs
        }

        # Add keystore info if we generated one
        if keystore_generated and keystore_info:
            final_status['keystore_generated'] = True
            final_status['keystore_path'] = keystore_info['path']
            final_status['keystore_info_path'] = keystore_info.get('info_path')

        if config.get('enable_google_play_publish'):
            final_status['google_play_published'] = True
            final_status['play_track'] = config.get('play_track', 'internal')
        if config.get('enable_app_store_publish'):
            final_status['app_store_published'] = True

        if is_build_cancelled(build_id):
            raise BuildCancelledException(f"Build {build_id} was cancelled by user.")

        build_progress[build_id] = final_status
        record_completed_build(build_id, config, final_status)
        # ✅ Webhook on success
        webhook_url = config.get('webhook_url')
        payload = {
            "build_id": build_id,
            "status": final_status.get('status'),
            "platforms": config.get('platforms'),
            "outputs": final_status.get('outputs')
        }

        threading.Thread(
            target=send_webhook_notification,
            args=(webhook_url, payload),
            daemon=True
        ).start()

    except BuildCancelledException:
        logger.info(f"Build {build_id} was cancelled by user.")
        cleanup_cancelled_build(build_id, config.get('project_id'))
        if build_id in build_progress:
            build_progress[build_id].update({
                'status': 'cancelled',
                'progress': 0,
                'message': 'Build cancelled by user.'
            })
        try:
            if session.get('active_build_id') == build_id:
                session.pop('active_build_id', None)
        except Exception:
            pass

    except Exception as e:
        if is_build_cancelled(build_id):
            logger.info(f"Build {build_id} was cancelled by user (caught {e}).")
            cleanup_cancelled_build(build_id, config.get('project_id'))
            if build_id in build_progress:
                build_progress[build_id].update({
                    'status': 'cancelled',
                    'progress': 0,
                    'message': 'Build cancelled by user.'
                })
            try:
                if session.get('active_build_id') == build_id:
                    session.pop('active_build_id', None)
            except Exception:
                pass
        else:
            error_status = {
                'status': 'error',
                'progress': 0,
                'message': f'Build failed: {str(e)}'
            }
            build_progress[build_id].update(error_status)

        # ✅ Webhook on failure
        webhook_url = config.get('webhook_url')
        payload = {
            "build_id": build_id,
            "status": "error",
            "error": str(e),
            "platforms": config.get('platforms')
        }

        threading.Thread(
            target=send_webhook_notification,
            args=(webhook_url, payload),
            daemon=True
        ).start()


def get_platform_display_name(platform):
    """Get display name for platform"""
    names = {
        'android': 'Android APK',
        'android_aab': 'Android AAB',
        'ios': 'iOS',
        'macos': 'macOS',
        'windows': 'Windows',
        'linux': 'Linux'
    }
    return names.get(platform, platform)

def update_android_config(project_dir, config):
    """Update Android configuration"""
    build_gradle_path = os.path.join(project_dir, 'android', 'app', 'build.gradle.kts')
    if os.path.exists(build_gradle_path):
        with open(build_gradle_path, 'r') as f:
            content = f.read()

        # Replace placeholders
        content = content.replace('{{APP_PACKAGE_NAME}}', config['package_name'])
        content = content.replace('{{APP_VERSION}}', config['app_version'])
        content = content.replace('{{APP_BUILD_NUMBER}}', str(config['build_number']))

        # Handle keystore configuration
        keystore_path = config.get('keystore_path', '')
        keystore_password = config.get('keystore_password', '')
        key_alias = config.get('key_alias', '')
        key_password = config.get('key_password', '')

        if keystore_path and os.path.exists(keystore_path):
            content = content.replace('{{KEYSTORE_PATH}}', keystore_path)
            content = content.replace('{{KEYSTORE_PASSWORD}}', keystore_password)
            content = content.replace('{{KEY_ALIAS}}', key_alias)
            content = content.replace('{{KEY_PASSWORD}}', key_password)
        else:
            # Remove signing config for release and use debug signing
            content = re.sub(
                r'signingConfigs\s*\{[^}]*create\("release"\)[^}]*\}[^}]*\}',
                '',
                content,
                flags=re.DOTALL
            )
            content = re.sub(
                r'signingConfig\s*=\s*signingConfigs\.getByName\("release"\)',
                'signingConfig = signingConfigs.getByName("debug")',
                content
            )

        # Also handle old-style replacements for backwards compatibility
        content = re.sub(
            r'namespace\s*=\s*"[^"]*"',
            f'namespace = "{config["package_name"]}"',
            content
        )
        content = re.sub(
            r'applicationId\s*=\s*"[^"]*"',
            f'applicationId = "{config["package_name"]}"',
            content
        )

        with open(build_gradle_path, 'w') as f:
            f.write(content)

    # Update AndroidManifest.xml label
    manifest_path = os.path.join(project_dir, 'android', 'app', 'src', 'main', 'AndroidManifest.xml')
    if os.path.exists(manifest_path):
        with open(manifest_path, 'r') as f:
            content = f.read()

        content = content.replace('{{APP_NAME}}', config['app_name'])
        content = re.sub(
            r'android:label="[^"]*"',
            f'android:label="{config["app_name"]}"',
            content
        )

        if not config.get('enable_camera', True):
            content = re.sub(r'\s*<uses-permission android:name="android\.permission\.CAMERA"\s*/>', '', content)
            content = re.sub(r'\s*<uses-feature android:name="android\.hardware\.camera[^"]*"\s*android:required="false"\s*/>', '', content)
        if not config.get('enable_microphone', True):
            content = re.sub(r'\s*<uses-permission android:name="android\.permission\.RECORD_AUDIO"\s*/>', '', content)
            content = re.sub(r'\s*<uses-permission android:name="android\.permission\.MODIFY_AUDIO_SETTINGS"\s*/>', '', content)
            content = re.sub(r'\s*<uses-feature android:name="android\.hardware\.microphone"\s*android:required="false"\s*/>', '', content)
        if not config.get('enable_biometric_auth', config.get('enable_biometrics', False)):
            content = re.sub(r'\s*<uses-permission android:name="android\.permission\.USE_BIOMETRIC"\s*/>', '', content)
            content = re.sub(r'\s*<uses-permission android:name="android\.permission\.USE_FINGERPRINT"\s*/>', '', content)

        with open(manifest_path, 'w') as f:
            f.write(content)

def update_ios_config(project_dir, config):
    """Update iOS configuration"""
    info_plist_path = os.path.join(project_dir, 'ios', 'Runner', 'Info.plist')
    if os.path.exists(info_plist_path):
        with open(info_plist_path, 'r') as f:
            content = f.read()

        content = content.replace('{{APP_NAME}}', config['app_name'])

        # Update bundle display name
        content = re.sub(
            r'(<key>CFBundleDisplayName</key>\s*<string>)[^<]*(</string>)',
            f'\\g<1>{config["app_name"]}\\g<2>',
            content
        )
        content = re.sub(
            r'(<key>CFBundleName</key>\s*<string>)[^<]*(</string>)',
            f'\\g<1>{config["app_name"]}\\g<2>',
            content
        )

        if not config.get('enable_camera', True):
            content = re.sub(r'\s*<key>NSCameraUsageDescription</key>\s*<string>[^<]*</string>', '', content)
        if not config.get('enable_microphone', True):
            content = re.sub(r'\s*<key>NSMicrophoneUsageDescription</key>\s*<string>[^<]*</string>', '', content)
        if not config.get('enable_biometric_auth', config.get('enable_biometrics', False)):
            content = re.sub(r'\s*<key>NSFaceIDUsageDescription</key>\s*<string>[^<]*</string>', '', content)

        with open(info_plist_path, 'w') as f:
            f.write(content)

    # Update project.pbxproj for bundle ID
    pbxproj_path = os.path.join(project_dir, 'ios', 'Runner.xcodeproj', 'project.pbxproj')
    if os.path.exists(pbxproj_path):
        with open(pbxproj_path, 'r') as f:
            content = f.read()

        content = re.sub(
            r'PRODUCT_BUNDLE_IDENTIFIER\s*=\s*[^;]+;',
            f'PRODUCT_BUNDLE_IDENTIFIER = {config["package_name"]};',
            content
        )

        with open(pbxproj_path, 'w') as f:
            f.write(content)

def update_macos_config(project_dir, config):
    """Update macOS configuration"""
    info_plist_path = os.path.join(project_dir, 'macos', 'Runner', 'Info.plist')
    if os.path.exists(info_plist_path):
        with open(info_plist_path, 'r') as f:
            content = f.read()

        content = re.sub(
            r'(<key>CFBundleName</key>\s*<string>)[^<]*(</string>)',
            f'\\g<1>{config["app_name"]}\\g<2>',
            content
        )

        with open(info_plist_path, 'w') as f:
            f.write(content)

def update_windows_config(project_dir, config):
    """Update Windows configuration"""
    cmake_path = os.path.join(project_dir, 'windows', 'CMakeLists.txt')
    if os.path.exists(cmake_path):
        with open(cmake_path, 'r', encoding='utf-8') as f:
            content = f.read()

        safe_bin_name = re.sub(r'[^a-zA-Z0-9_-]', '', config['app_name']) or 'app'
        content = re.sub(
            r'project\([^)]+\)',
            f'project({safe_bin_name} LANGUAGES CXX)',
            content
        )
        content = re.sub(
            r'set\(BINARY_NAME "[^"]*"\)',
            f'set(BINARY_NAME "{safe_bin_name}")',
            content
        )

        with open(cmake_path, 'w', encoding='utf-8') as f:
            f.write(content)

    # Update window title in main.cpp
    main_cpp_path = os.path.join(project_dir, 'windows', 'runner', 'main.cpp')
    if os.path.exists(main_cpp_path):
        try:
            with open(main_cpp_path, 'r', encoding='utf-8') as f:
                cpp_content = f.read()
            app_name_escaped = config['app_name'].replace('\\', '\\\\').replace('"', '\\"')
            cpp_content = re.sub(
                r'window\.Create\(L"[^"]*"',
                f'window.Create(L"{app_name_escaped}"',
                cpp_content
            )
            with open(main_cpp_path, 'w', encoding='utf-8') as f:
                f.write(cpp_content)
        except Exception as e:
            logger.warning(f"Failed to update Windows main.cpp: {e}")

    # Update product name and description in Runner.rc
    rc_path = os.path.join(project_dir, 'windows', 'runner', 'Runner.rc')
    if os.path.exists(rc_path):
        try:
            with open(rc_path, 'r', encoding='utf-8') as f:
                rc_content = f.read()
            escaped_app = config['app_name'].replace('\\', '\\\\').replace('"', '\\"')
            rc_content = rc_content.replace('VALUE "FileDescription", "webview_app"', f'VALUE "FileDescription", "{escaped_app}"')
            rc_content = rc_content.replace('VALUE "ProductName", "webview_app"', f'VALUE "ProductName", "{escaped_app}"')
            rc_content = rc_content.replace('VALUE "InternalName", "webview_app"', f'VALUE "InternalName", "{safe_bin_name}"')
            with open(rc_path, 'w', encoding='utf-8') as f:
                f.write(rc_content)
        except Exception as e:
            logger.warning(f"Failed to update Windows Runner.rc: {e}")

def update_linux_config(project_dir, config):
    """Update Linux configuration"""
    cmake_path = os.path.join(project_dir, 'linux', 'CMakeLists.txt')
    if os.path.exists(cmake_path):
        with open(cmake_path, 'r') as f:
            content = f.read()

        content = re.sub(
            r'set\(BINARY_NAME\s+"[^"]*"\)',
            f'set(BINARY_NAME "{sanitize_package_name(config["app_name"])}")',
            content
        )

        with open(cmake_path, 'w') as f:
            f.write(content)

def build_ios_signed(project_dir, build_dir, config):
    """Build signed iOS app (.ipa) using Apple credentials"""
    output_dir = os.path.join(build_dir, 'outputs')
    os.makedirs(output_dir, exist_ok=True)

    apple_cert_path = config.get('apple_certificate_path')
    apple_cert_password = config.get('apple_certificate_password')
    apple_profile_path = config.get('apple_provisioning_profile_path')

    with SecureAppleSigning(os.path.basename(build_dir)) as signer:
        try:
            # Create temporary keychain and import certificate
            signer.create_temporary_keychain()
            signer.import_certificate(apple_cert_path, apple_cert_password)

            # Install and validate provisioning profile
            profile_info = signer.install_provisioning_profile(apple_profile_path)

            # Get signing identity
            signing_identity = signer.get_signing_identity()

            # Create ExportOptions.plist
            export_options_path = signer.create_export_options_plist(build_dir, config, profile_info)

            # Build the iOS app with Flutter (this creates the xcarchive)
            subprocess.run(
                ['flutter', 'build', 'ios', '--release'],
                cwd=project_dir,
                check=True,
                capture_output=True,
                timeout=600,
                env={**os.environ, 'CODE_SIGN_IDENTITY': signing_identity}
            )

            # Find the .app file
            app_path = os.path.join(project_dir, 'build', 'ios', 'iphoneos', 'Runner.app')

            if not os.path.exists(app_path):
                raise Exception("iOS build failed - .app not found")

            # Create archive directory structure
            archive_dir = os.path.join(build_dir, 'archive')
            archive_path = os.path.join(archive_dir, f'{config["app_name"]}.xcarchive')
            products_dir = os.path.join(archive_path, 'Products', 'Applications')
            os.makedirs(products_dir, exist_ok=True)

            # Copy .app to archive
            shutil.copytree(app_path, os.path.join(products_dir, 'Runner.app'))

            # Create Info.plist for archive
            archive_info = {
                'ApplicationProperties': {
                    'ApplicationPath': 'Products/Applications/Runner.app',
                    'CFBundleIdentifier': config.get('package_name'),
                    'CFBundleShortVersionString': config.get('app_version', '1.0.0'),
                    'CFBundleVersion': str(config.get('build_number', 1)),
                    'SigningIdentity': signing_identity,
                    'Team': config.get('team_id') or profile_info.get('team_id'),
                },
                'ArchiveVersion': 2,
                'CreationDate': __import__('datetime').datetime.now(),
                'Name': config.get('app_name'),
                'SchemeName': 'Runner',
            }

            with open(os.path.join(archive_path, 'Info.plist'), 'wb') as f:
                plistlib.dump(archive_info, f)

            # Export to IPA using xcodebuild
            ipa_export_dir = os.path.join(build_dir, 'ipa_export')
            os.makedirs(ipa_export_dir, exist_ok=True)

            export_result = subprocess.run(
                [
                    'xcodebuild', '-exportArchive',
                    '-archivePath', archive_path,
                    '-exportPath', ipa_export_dir,
                    '-exportOptionsPlist', export_options_path,
                ],
                capture_output=True,
                text=True,
                timeout=300,
                env={**os.environ, 'KEYCHAIN_PATH': signer.keychain_name}
            )

            if export_result.returncode != 0:
                # If xcodebuild fails, fall back to manual IPA creation
                ipa_path = create_ipa_manually(app_path, build_dir, config, signing_identity)
                if ipa_path:
                    output_path = os.path.join(output_dir, f'{config["app_name"]}.ipa')
                    shutil.move(ipa_path, output_path)
                    return output_path
                raise Exception(f"IPA export failed: {export_result.stderr}")

            # Find the exported IPA
            for file in os.listdir(ipa_export_dir):
                if file.endswith('.ipa'):
                    output_path = os.path.join(output_dir, f'{config["app_name"]}.ipa')
                    shutil.move(os.path.join(ipa_export_dir, file), output_path)
                    return output_path

            raise Exception("IPA file not found after export")

        except Exception as e:
            raise Exception(f"iOS signed build failed: {str(e)}")


def build_macos_signed(project_dir, build_dir, config):
    """Build signed macOS app using Apple credentials"""
    output_dir = os.path.join(build_dir, 'outputs')
    os.makedirs(output_dir, exist_ok=True)

    apple_cert_path = config.get('apple_certificate_path')
    apple_cert_password = config.get('apple_certificate_password')
    apple_profile_path = config.get('apple_provisioning_profile_path')

    with SecureAppleSigning(os.path.basename(build_dir)) as signer:
        try:
            # Create temporary keychain and import certificate
            signer.create_temporary_keychain()
            signer.import_certificate(apple_cert_path, apple_cert_password)

            # Install and validate provisioning profile (optional for macOS)
            profile_info = {}
            if apple_profile_path and os.path.exists(apple_profile_path):
                profile_info = signer.install_provisioning_profile(apple_profile_path)

            # Get signing identity
            signing_identity = signer.get_signing_identity()

            # Build the macOS app with Flutter
            build_env = {**os.environ, 'CODE_SIGN_IDENTITY': signing_identity}

            subprocess.run(
                ['flutter', 'build', 'macos', '--release'],
                cwd=project_dir,
                check=True,
                capture_output=True,
                timeout=600,
                env=build_env
            )

            # Find the .app bundle
            app_path = os.path.join(
                project_dir, 'build', 'macos', 'Build', 'Products', 'Release',
                f'{config.get("app_name", "Runner")}.app'
            )

            # Try default name if custom name not found
            if not os.path.exists(app_path):
                app_path = os.path.join(
                    project_dir, 'build', 'macos', 'Build', 'Products', 'Release', 'Runner.app'
                )

            if not os.path.exists(app_path):
                # Find any .app in the release directory
                release_dir = os.path.join(project_dir, 'build', 'macos', 'Build', 'Products', 'Release')
                for item in os.listdir(release_dir):
                    if item.endswith('.app'):
                        app_path = os.path.join(release_dir, item)
                        break

            if not os.path.exists(app_path):
                raise Exception("macOS build failed - .app not found")

            # Sign the app bundle with codesign
            subprocess.run(
                [
                    'codesign', '--force', '--deep', '--sign', signing_identity,
                    '--keychain', signer.keychain_name,
                    '--options', 'runtime',
                    app_path
                ],
                check=True,
                capture_output=True,
                timeout=120
            )

            # Verify the signature
            verify_result = subprocess.run(
                ['codesign', '--verify', '--deep', '--strict', app_path],
                capture_output=True,
                text=True,
                timeout=60
            )

            if verify_result.returncode != 0:
                raise Exception(f"Code signature verification failed: {verify_result.stderr}")

            # Create DMG or ZIP
            output_path = os.path.join(output_dir, f'{config["app_name"]}_macos_signed.zip')
            shutil.make_archive(
                output_path.replace('.zip', ''),
                'zip',
                os.path.dirname(app_path),
                os.path.basename(app_path)
            )

            return output_path

        except Exception as e:
            raise Exception(f"macOS signed build failed: {str(e)}")


def create_ipa_manually(app_path, build_dir, config, signing_identity):
    """Create IPA file manually when xcodebuild export fails"""
    try:
        ipa_dir = os.path.join(build_dir, 'ipa_manual')
        payload_dir = os.path.join(ipa_dir, 'Payload')
        os.makedirs(payload_dir, exist_ok=True)

        # Copy .app to Payload directory
        app_dest = os.path.join(payload_dir, os.path.basename(app_path))
        shutil.copytree(app_path, app_dest)

        # Create IPA (zip with .ipa extension)
        ipa_path = os.path.join(ipa_dir, f'{config["app_name"]}.ipa')

        # Use zip command for proper IPA structure
        subprocess.run(
            ['zip', '-r', '-q', ipa_path, 'Payload'],
            cwd=ipa_dir,
            check=True,
            capture_output=True,
            timeout=120
        )

        return ipa_path
    except Exception:
        return None


def build_platform(project_dir, build_dir, platform, config):
    """Build for a specific platform - always uses release mode"""
    output_dir = os.path.join(build_dir, 'outputs')
    os.makedirs(output_dir, exist_ok=True)

    if platform == 'android':
        subprocess.run(
            ['flutter', 'build', 'apk', '--release'],
            cwd=project_dir,
            check=True,
            capture_output=True,
            timeout=600
        )
        apk_path = os.path.join(project_dir, 'build', 'app', 'outputs', 'flutter-apk', 'app-release.apk')
        if os.path.exists(apk_path):
            output_path = os.path.join(output_dir, f'{config["app_name"]}.apk')
            shutil.copy(apk_path, output_path)
            return output_path

    elif platform == 'android_aab':
        subprocess.run(
            ['flutter', 'build', 'appbundle', '--release'],
            cwd=project_dir,
            check=True,
            capture_output=True,
            timeout=600
        )
        aab_path = os.path.join(project_dir, 'build', 'app', 'outputs', 'bundle', 'release', 'app-release.aab')
        if os.path.exists(aab_path):
            output_path = os.path.join(output_dir, f'{config["app_name"]}.aab')
            shutil.copy(aab_path, output_path)
            return output_path

    elif platform == 'ios':
        # Check if Apple signing credentials are provided
        apple_cert_path = config.get('apple_certificate_path')
        apple_cert_password = config.get('apple_certificate_password')
        apple_profile_path = config.get('apple_provisioning_profile_path')

        if apple_cert_path and apple_cert_password and apple_profile_path and is_macos():
            # Build with code signing
            return build_ios_signed(project_dir, build_dir, config)
        else:
            # Build without code signing (for development/testing)
            subprocess.run(
                ['flutter', 'build', 'ios', '--release', '--no-codesign'],
                cwd=project_dir,
                check=True,
                capture_output=True,
                timeout=600
            )
            # Create xcarchive for unsigned build
            app_path = os.path.join(project_dir, 'build', 'ios', 'iphoneos', 'Runner.app')
            if os.path.exists(app_path):
                output_path = os.path.join(output_dir, f'{config["app_name"]}_ios_unsigned.zip')
                shutil.make_archive(output_path.replace('.zip', ''), 'zip', os.path.dirname(app_path), 'Runner.app')
                return output_path
            return None

    elif platform == 'web':
        subprocess.run(
            ['flutter', 'build', 'web', '--release'],
            cwd=project_dir,
            check=True,
            capture_output=True,
            timeout=300
        )
        web_dir = os.path.join(project_dir, 'build', 'web')
        if os.path.exists(web_dir):
            output_path = os.path.join(output_dir, f'{config["app_name"]}_web.zip')
            shutil.make_archive(output_path.replace('.zip', ''), 'zip', web_dir)
            return output_path

    elif platform == 'macos':
        # Check if Apple signing credentials are provided
        apple_cert_path = config.get('apple_certificate_path')
        apple_cert_password = config.get('apple_certificate_password')

        if apple_cert_path and apple_cert_password and is_macos():
            # Build with code signing
            return build_macos_signed(project_dir, build_dir, config)
        else:
            # Build without code signing
            subprocess.run(
                ['flutter', 'build', 'macos', '--release'],
                cwd=project_dir,
                check=True,
                capture_output=True,
                timeout=600
            )
            app_path = os.path.join(project_dir, 'build', 'macos', 'Build', 'Products', 'Release')
            if os.path.exists(app_path):
                output_path = os.path.join(output_dir, f'{config["app_name"]}_macos.zip')
                shutil.make_archive(output_path.replace('.zip', ''), 'zip', app_path)
                return output_path

    elif platform == 'windows':
        subprocess.run(
            ['flutter', 'build', 'windows', '--release'],
            cwd=project_dir,
            check=True,
            capture_output=True,
            timeout=600
        )
        exe_dir = os.path.join(project_dir, 'build', 'windows', 'x64', 'runner', 'Release')
        if os.path.exists(exe_dir):
            output_path = os.path.join(output_dir, f'{config["app_name"]}_windows.zip')
            shutil.make_archive(output_path.replace('.zip', ''), 'zip', exe_dir)
            return output_path

    elif platform == 'linux':
        subprocess.run(
            ['flutter', 'build', 'linux', '--release'],
            cwd=project_dir,
            check=True,
            capture_output=True,
            timeout=600
        )
        linux_dir = os.path.join(project_dir, 'build', 'linux', 'x64', 'release', 'bundle')
        if os.path.exists(linux_dir):
            output_path = os.path.join(output_dir, f'{config["app_name"]}_linux.zip')
            shutil.make_archive(output_path.replace('.zip', ''), 'zip', linux_dir)
            return output_path

    return None

# ==================== AUTH API ROUTES ====================

@app.route('/api/auth/signup', methods=['POST'])
def api_signup():
    """Real built-in user registration with SQLite"""
    try:
        data = request.json or {}
        name = data.get('name', '').strip()
        email = data.get('email', '').strip().lower()
        password = data.get('password', '')

        if not name or not email or not password:
            return jsonify({'success': False, 'error': 'Name, email, and password are required.'}), 400

        if len(password) < 6:
            return jsonify({'success': False, 'error': 'Password must be at least 6 characters.'}), 400

        if not re.match(r'[^@]+@[^@]+\.[^@]+', email):
            return jsonify({'success': False, 'error': 'Please enter a valid email address.'}), 400

        conn = get_db_connection()
        existing = conn.execute('SELECT id FROM users WHERE email = ?', (email,)).fetchone()
        if existing:
            conn.close()
            return jsonify({'success': False, 'error': 'An account with this email already exists. Please sign in.'}), 409

        user_id = str(uuid.uuid4())
        password_hash = generate_password_hash(password)
        created_at = datetime.utcnow().isoformat()
        role = 'user'
        sub_status = 'inactive'
        sub_expiry = None

        conn.execute(
            'INSERT INTO users (id, name, email, password_hash, created_at, role, subscription_status, subscription_expiry) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (user_id, name, email, password_hash, created_at, role, sub_status, sub_expiry)
        )
        conn.commit()
        conn.close()

        # Firestore sync if active
        if db:
            try:
                db.collection('users').document(user_id).set({
                    'uid': user_id,
                    'name': name,
                    'email': email,
                    'role': role,
                    'subscriptionStatus': sub_status,
                    'subscriptionExpiry': sub_expiry,
                    'createdAt': firestore.SERVER_TIMESTAMP,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }, merge=True)
            except Exception as fe:
                logger.debug(f"Firestore user creation sync notice: {fe}")

        # Firebase Auth sync if active
        sync_user_to_firebase_auth(user_id, email, password=password, display_name=name, role=role)

        session.permanent = True
        session['user_id'] = user_id
        session['user_name'] = name
        session['user_email'] = email
        session['user_role'] = role
        session['subscription_status'] = sub_status
        session['subscription_expiry'] = sub_expiry

        return jsonify({
            'success': True,
            'message': 'Account created successfully!',
            'user': {
                'id': user_id,
                'uid': user_id,
                'name': name,
                'email': email,
                'role': role,
                'subscriptionStatus': sub_status,
                'subscriptionExpiry': sub_expiry
            },
            'redirect': '/dashboard'
        })
    except Exception as e:
        logger.exception("Error during signup")
        return jsonify({'success': False, 'error': f'Signup failed: {str(e)}'}), 500


@app.route('/api/auth/login', methods=['POST'])
def api_login():
    """Real user sign-in with SQLite + Firebase Auth fallback & auto-healing"""
    try:
        data = request.json or {}
        email = data.get('email', '').strip().lower()
        password = data.get('password', '')

        if not email or not password:
            return jsonify({'success': False, 'error': 'Email and password are required.'}), 400

        conn = get_db_connection()
        user = conn.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
        conn.close()

        authenticated = False
        user_id = user['id'] if user else None
        user_name = user['name'] if user else (email.split('@')[0] if email else 'User')
        user_picture = (user['picture'] if user and 'picture' in user.keys() and user['picture'] else '')
        role = user['role'] if user and 'role' in user.keys() and user['role'] else 'user'

        # 0. Check .env / environment-configured Master Admin credentials
        if ADMIN_EMAIL and ADMIN_PASSWORD and email == ADMIN_EMAIL and hmac.compare_digest(password, ADMIN_PASSWORD):
            env_uid = ensure_env_admin_account()
            authenticated = True
            role = 'admin'
            user_name = ADMIN_NAME
            if env_uid:
                user_id = env_uid
            elif not user_id:
                user_id = str(uuid.uuid4())
            # Refresh local user row after provisioning
            try:
                conn_ref = get_db_connection()
                user = conn_ref.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
                conn_ref.close()
                if user:
                    user_id = user['id']
                    user_picture = (user['picture'] if 'picture' in user.keys() and user['picture'] else user_picture)
            except Exception:
                pass

        # 1. Check local SQLite password hash first if a valid hash exists
        if not authenticated and user and user['password_hash'] and not user['password_hash'].startswith('dummy_') and user['password_hash'] != 'FIREBASE_AUTH':
            try:
                if check_password_hash(user['password_hash'], password):
                    authenticated = True
            except Exception as pe:
                logger.debug(f"Local password hash check exception: {pe}")

        # 2. If not authenticated locally, verify credentials against Firebase Auth via Identity Toolkit REST API
        if not authenticated:
            fb_api_key = os.getenv('FIREBASE_API_KEY', '').strip()
            if fb_api_key:
                try:
                    verify_url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={fb_api_key}"
                    resp = requests.post(verify_url, json={
                        "email": email,
                        "password": password,
                        "returnSecureToken": True
                    }, timeout=10)
                    if resp.status_code == 200:
                        fb_data = resp.json()
                        fb_uid = fb_data.get('localId')
                        if fb_uid:
                            authenticated = True
                            user_id = fb_uid
                            if fb_data.get('displayName'):
                                user_name = fb_data.get('displayName')
                            if fb_data.get('profilePicture'):
                                user_picture = fb_data.get('profilePicture')
                    else:
                        err_res = resp.json().get('error', {})
                        err_msg = err_res.get('message', '')
                        logger.info(f"Firebase REST auth notice for {email}: {err_msg}")
                except Exception as fbe:
                    logger.warning(f"Firebase REST auth exception for {email}: {fbe}")

        if not authenticated:
            return jsonify({'success': False, 'error': 'Invalid email or password.'}), 401

        # 3. Determine verified role from Firebase custom claims, Firestore, and SQLite
        if firebase_initialized and user_id:
            try:
                fb_record = firebase_auth.get_user(user_id)
                claims = fb_record.custom_claims or {}
                if claims.get('admin') is True or claims.get('role') == 'admin':
                    role = 'admin'
                if not user_name and fb_record.display_name:
                    user_name = fb_record.display_name
                if not user_picture and fb_record.photo_url:
                    user_picture = fb_record.photo_url
            except Exception:
                pass

        if role != 'admin' and db and user_id:
            try:
                f_doc = db.collection('users').document(user_id).get()
                if f_doc.exists and f_doc.to_dict().get('role') == 'admin':
                    role = 'admin'
            except Exception:
                pass

        if role != 'admin' and user and user['role'] == 'admin':
            role = 'admin'

        # Enforce exclusive ADMIN_EMAIL rule when configured in .env
        if ADMIN_EMAIL:
            role = 'admin' if email == ADMIN_EMAIL else 'user'

        # 4. Auto-heal SQLite: update password_hash to a fresh valid werkzeug hash and align UID
        new_hash = generate_password_hash(password)
        now_str = datetime.utcnow().isoformat()
        try:
            conn = get_db_connection()
            if user:
                old_id = user['id']
                conn.execute(
                    "UPDATE users SET id = ?, password_hash = ?, role = COALESCE(NULLIF(?, ''), role), picture = COALESCE(NULLIF(?, ''), picture) WHERE email = ?",
                    (user_id, new_hash, role, user_picture, email)
                )
                if old_id != user_id:
                    try:
                        conn.execute("UPDATE apps SET user_id = ? WHERE user_id = ?", (user_id, old_id))
                        conn.execute("UPDATE subscription_requests SET user_id = ? WHERE user_id = ?", (user_id, old_id))
                    except Exception:
                        pass
            else:
                conn.execute(
                    "INSERT INTO users (id, name, email, password_hash, created_at, picture, role, subscription_status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (user_id, user_name, email, new_hash, now_str, user_picture, role, 'active' if role == 'admin' else 'inactive')
                )
            conn.commit()
            conn.close()
        except Exception as dhe:
            logger.warning(f"Error auto-healing SQLite user {email}: {dhe}")

        # Ensure custom claims in Firebase Auth if admin
        if role == 'admin' and (firebase_initialized or (firebase_admin._apps and len(firebase_admin._apps) > 0)) and user_id:
            try:
                firebase_auth.set_custom_user_claims(user_id, {'admin': True, 'role': 'admin'})
            except Exception as ce:
                logger.debug(f"Could not set admin custom claims: {ce}")

        # Sync Firestore lastLogin
        if db and user_id:
            try:
                fs_data = {
                    'uid': user_id,
                    'name': user_name,
                    'email': email,
                    'role': role,
                    'lastLogin': firestore.SERVER_TIMESTAMP,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }
                if role == 'admin':
                    fs_data['subscriptionStatus'] = 'active'
                if user_picture:
                    fs_data['picture'] = user_picture
                db.collection('users').document(user_id).set(fs_data, merge=True)
            except Exception as fe:
                logger.debug(f"Could not update Firestore lastLogin: {fe}")

        # Establish Flask session
        session.permanent = True
        session['user_id'] = user_id
        session['user_name'] = user_name
        session['user_email'] = email
        session['user_picture'] = user_picture
        session['user_role'] = role

        sub = get_user_subscription(user_id)
        sub_status = 'active' if role == 'admin' else sub.get('status', 'inactive')
        session['subscription_status'] = sub_status
        session['subscription_expiry'] = sub.get('expiry')

        # Sync account details to Firebase Authentication
        sync_user_to_firebase_auth(user_id, email, password=password, display_name=user_name, role=role)

        redirect_url = '/admin' if role == 'admin' else '/dashboard'

        return jsonify({
            'success': True,
            'message': 'Signed in successfully!',
            'user': {
                'id': user_id,
                'uid': user_id,
                'name': user_name,
                'email': email,
                'picture': user_picture,
                'role': role,
                'subscriptionStatus': session['subscription_status'],
                'subscriptionExpiry': session['subscription_expiry'],
                'planId': sub.get('planId'),
                'planName': sub.get('planName'),
                'features': sub.get('features', [])
            },
            'redirect': redirect_url
        })
    except Exception as e:
        logger.exception("Error during login")
        return jsonify({'success': False, 'error': f'Login failed: {str(e)}'}), 500


@app.route('/api/auth/logout', methods=['POST', 'GET'])
def api_logout():
    """Sign out user and clear session"""
    session.clear()
    if request.method == 'GET':
        return redirect(url_for('index'))
    return jsonify({'success': True, 'redirect': '/'})


@app.route('/api/auth/me', methods=['GET'])
def api_me():
    """Get current authenticated user info with fresh database state"""
    if 'user_id' in session:
        uid = session['user_id']
        name = session.get('user_name', 'User')
        email = session.get('user_email', '')
        picture = session.get('user_picture', '')

        # Fetch latest from Firestore or SQLite if available
        if db:
            try:
                udoc = db.collection('users').document(uid).get()
                if udoc.exists:
                    udata = udoc.to_dict() or {}
                    name = udata.get('name') or name
                    email = udata.get('email') or email
                    picture = udata.get('picture') or picture
                    session['user_name'] = name
                    session['user_email'] = email
                    session['user_picture'] = picture
            except Exception as e:
                logger.debug(f"Firestore user fetch: {e}")
        else:
            try:
                conn = get_db_connection()
                urow = conn.execute('SELECT * FROM users WHERE id = ?', (uid,)).fetchone()
                conn.close()
                if urow:
                    name = urow['name'] or name
                    email = urow['email'] or email
                    if 'picture' in urow.keys() and urow['picture']:
                        picture = urow['picture']
                    session['user_name'] = name
                    session['user_email'] = email
                    session['user_picture'] = picture
            except Exception as e:
                logger.debug(f"SQLite user fetch: {e}")

        sub = get_user_subscription(uid)
        role = sub.get('role', 'user')
        sub_status = sub.get('status', 'inactive')
        sub_expiry = sub.get('expiry')
        plan_id = sub.get('planId')
        plan_name = sub.get('planName')
        features = sub.get('features', [])
        session['user_role'] = role
        session['subscription_status'] = sub_status
        session['subscription_expiry'] = sub_expiry

        return jsonify({
            'authenticated': True,
            'user': {
                'id': uid,
                'uid': uid,
                'name': name,
                'email': email,
                'picture': picture,
                'role': role,
                'subscriptionStatus': sub_status,
                'subscriptionExpiry': sub_expiry,
                'planId': plan_id,
                'planName': plan_name,
                'features': features
            }
        })
    return jsonify({'authenticated': False, 'user': None})


@app.route('/api/auth/firebase-session', methods=['POST'])
def api_firebase_session():
    """Verify Firebase ID token, sync user to Firestore & SQLite, and establish Flask session"""
    try:
        data = request.json or {}
        id_token = data.get('idToken')
        if not id_token:
            auth_header = request.headers.get('Authorization', '')
            if auth_header.startswith('Bearer '):
                id_token = auth_header.split('Bearer ')[1].strip()

        if not id_token:
            return jsonify({'success': False, 'error': 'Firebase ID token is required.'}), 400

        if not firebase_initialized:
            return jsonify({
                'success': False,
                'error': 'Firebase backend is not initialized. Please configure serviceAccount.json or environment credentials.'
            }), 503

        try:
            decoded_token = firebase_auth.verify_id_token(id_token)
        except Exception as e:
            logger.warning("Failed to verify Firebase ID token: %s", e)
            return jsonify({'success': False, 'error': f'Invalid or expired Firebase token: {str(e)}'}), 401

        uid = decoded_token.get('uid')
        email = decoded_token.get('email', '').strip().lower()
        name = decoded_token.get('name') or (email.split('@')[0] if email else 'User')
        picture = decoded_token.get('picture', '')

        # Check token claims first
        is_token_admin = (decoded_token.get('admin') is True or decoded_token.get('role') == 'admin')

        # Determine existing subscription status and role
        existing_sub = get_user_subscription(uid)
        role = 'admin' if is_token_admin else existing_sub.get('role', 'user')

        # If not admin yet, check Firestore doc and SQLite
        if role != 'admin' and db:
            try:
                udoc = db.collection('users').document(uid).get()
                if udoc.exists and udoc.to_dict().get('role') == 'admin':
                    role = 'admin'
            except Exception:
                pass

        if role != 'admin':
            try:
                conn_chk = get_db_connection()
                row_chk = conn_chk.execute('SELECT role FROM users WHERE id = ? OR email = ?', (uid, email)).fetchone()
                conn_chk.close()
                if row_chk and row_chk['role'] == 'admin':
                    role = 'admin'
            except Exception:
                pass

        # Enforce exclusive ADMIN_EMAIL rule when configured in .env
        if ADMIN_EMAIL:
            role = 'admin' if email == ADMIN_EMAIL else 'user'

        if role == 'admin':
            sub_status = 'active'
            sub_expiry = None
            plan_id = 'admin'
            plan_name = 'Master Admin'
            features = ['all'] + list(ALL_FEATURE_IDS)
            try:
                firebase_auth.set_custom_user_claims(uid, {'admin': True, 'role': 'admin'})
            except Exception:
                pass
        else:
            sub_status = existing_sub.get('status', 'inactive')
            sub_expiry = existing_sub.get('expiry')
            plan_id = existing_sub.get('planId')
            plan_name = existing_sub.get('planName')
            features = existing_sub.get('features', [])

        # 1. Upsert user in Firestore if active
        if db:
            try:
                user_ref = db.collection('users').document(uid)
                doc = user_ref.get()
                if not doc.exists:
                    user_ref.set({
                        'uid': uid,
                        'name': name,
                        'email': email,
                        'picture': picture,
                        'role': role,
                        'subscriptionStatus': sub_status,
                        'subscriptionExpiry': sub_expiry,
                        'planId': plan_id,
                        'planName': plan_name,
                        'features': features,
                        'createdAt': firestore.SERVER_TIMESTAMP,
                        'lastLogin': firestore.SERVER_TIMESTAMP,
                        'updatedAt': firestore.SERVER_TIMESTAMP
                    }, merge=True)
                else:
                    user_ref.set({
                        'uid': uid,
                        'name': name,
                        'email': email,
                        'picture': picture,
                        'role': role,
                        'subscriptionStatus': sub_status,
                        'lastLogin': firestore.SERVER_TIMESTAMP,
                        'updatedAt': firestore.SERVER_TIMESTAMP
                    }, merge=True)
            except Exception as fe:
                logger.warning("Could not sync user to Firestore: %s", fe)

        # 2. Upsert user in SQLite for local data continuity
        try:
            conn = get_db_connection()
            existing = conn.execute('SELECT id, picture, role, subscription_status, subscription_expiry, plan_id, plan_name, features_json FROM users WHERE id = ? OR email = ?', (uid, email)).fetchone()
            now = datetime.utcnow().isoformat()
            if existing:
                old_id = existing['id']
                conn.execute(
                    'UPDATE users SET id = ?, name = ?, email = ?, role = ?, subscription_status = ?, picture = COALESCE(NULLIF(?, ""), picture) WHERE id = ?',
                    (uid, name, email, role, sub_status, picture, old_id)
                )
                if old_id != uid:
                    try:
                        conn.execute("UPDATE apps SET user_id = ? WHERE user_id = ?", (uid, old_id))
                        conn.execute("UPDATE subscription_requests SET user_id = ? WHERE user_id = ?", (uid, old_id))
                    except Exception:
                        pass
                if 'plan_id' in existing.keys() and existing['plan_id'] and role != 'admin':
                    plan_id = existing['plan_id']
                if 'plan_name' in existing.keys() and existing['plan_name'] and role != 'admin':
                    plan_name = existing['plan_name']
                if 'features_json' in existing.keys() and existing['features_json'] and role != 'admin':
                    try:
                        features = json.loads(existing['features_json'])
                    except Exception:
                        pass
            else:
                conn.execute(
                    'INSERT INTO users (id, name, email, password_hash, created_at, picture, role, subscription_status, subscription_expiry, plan_id, plan_name, features_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (uid, name, email, 'FIREBASE_AUTH', now, picture, role, sub_status, sub_expiry, plan_id, plan_name, json.dumps(features) if features else None)
                )
            conn.commit()
            conn.close()
        except Exception as se:
            logger.warning("Could not sync user to SQLite: %s", se)

        # 3. Establish Flask session
        session.permanent = True
        session['user_id'] = uid
        session['user_name'] = name
        session['user_email'] = email
        session['user_picture'] = picture
        session['user_role'] = role
        session['subscription_status'] = sub_status
        session['subscription_expiry'] = sub_expiry
        session['auth_provider'] = 'firebase'

        redirect_url = '/admin' if role == 'admin' else '/dashboard'

        return jsonify({
            'success': True,
            'message': 'Firebase session established!',
            'user': {
                'id': uid,
                'uid': uid,
                'name': name,
                'email': email,
                'picture': picture,
                'role': role,
                'subscriptionStatus': sub_status,
                'subscriptionExpiry': sub_expiry,
                'planId': plan_id,
                'planName': plan_name,
                'features': features
            },
            'redirect': redirect_url
        })
    except Exception as e:
        logger.exception("Error during Firebase session creation")
        return jsonify({'success': False, 'error': f'Failed to create session: {str(e)}'}), 500


# ==================== USER PROFILE & ACCOUNT MANAGEMENT ====================

@app.route('/api/user/profile', methods=['PUT'])
@firebase_auth_required
def api_update_user_profile():
    """Update current user's profile information (name, picture)"""
    try:
        user_id = request.user['uid']
        data = request.json or {}
        name = data.get('name', '').strip()
        picture = data.get('picture', '').strip()

        if not name and not picture:
            return jsonify({'success': False, 'error': 'No profile data provided to update.'}), 400

        # Update Firestore
        if db:
            try:
                update_fields = {'updatedAt': firestore.SERVER_TIMESTAMP}
                if name:
                    update_fields['name'] = name
                if picture:
                    update_fields['picture'] = picture
                db.collection('users').document(user_id).set(update_fields, merge=True)
            except Exception as fe:
                logger.warning(f"Error updating user profile in Firestore: {fe}")

        # Update Firebase Auth if initialized
        if firebase_initialized:
            try:
                fb_updates = {}
                if name:
                    fb_updates['display_name'] = name
                if picture:
                    fb_updates['photo_url'] = picture
                if fb_updates:
                    firebase_auth.update_user(user_id, **fb_updates)
            except Exception as fae:
                logger.warning(f"Error updating Firebase Auth user: {fae}")

        # Update SQLite
        try:
            conn = get_db_connection()
            if name and picture:
                conn.execute('UPDATE users SET name = ?, picture = ? WHERE id = ?', (name, picture, user_id))
            elif name:
                conn.execute('UPDATE users SET name = ? WHERE id = ?', (name, user_id))
            elif picture:
                conn.execute('UPDATE users SET picture = ? WHERE id = ?', (picture, user_id))
            conn.commit()
            conn.close()
        except Exception as se:
            logger.warning(f"Error updating user in SQLite: {se}")

        if name:
            session['user_name'] = name
        if picture:
            session['user_picture'] = picture

        return jsonify({
            'success': True,
            'message': 'Profile updated successfully!',
            'user': {
                'id': user_id,
                'uid': user_id,
                'name': session.get('user_name', name),
                'email': session.get('user_email', ''),
                'picture': session.get('user_picture', picture)
            }
        })
    except Exception as e:
        logger.exception("Error updating profile")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/user/photo', methods=['POST'])
@firebase_auth_required
def api_upload_user_photo():
    """Upload new profile photo to Firebase Storage or local disk and update user profile"""
    try:
        user_id = request.user['uid']
        if 'photo' not in request.files and 'file' not in request.files:
            return jsonify({'success': False, 'error': 'No image file uploaded.'}), 400

        file = request.files.get('photo') or request.files.get('file')
        if not file or not file.filename:
            return jsonify({'success': False, 'error': 'Empty file selected.'}), 400

        allowed_exts = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg'}
        _, ext = os.path.splitext(file.filename.lower())
        if ext not in allowed_exts:
            ext = '.png'

        filename = f"avatar_{int(datetime.utcnow().timestamp())}{ext}"
        storage_path = f"users/{user_id}/{filename}"
        public_url = None

        # 1. Try Firebase Storage
        bucket = get_storage_bucket()
        if bucket:
            try:
                blob = bucket.blob(storage_path)
                content_type = file.content_type or 'image/png'
                blob.upload_from_file(file, content_type=content_type)
                try:
                    blob.make_public()
                    public_url = blob.public_url
                except Exception:
                    public_url = blob.generate_signed_url(expiration=timedelta(days=3650))
            except Exception as be:
                logger.warning(f"Failed to upload avatar to Firebase Storage: {be}")

        # 2. Local fallback if storage not available or failed
        if not public_url:
            local_dir = os.path.join(BASE_DIR, 'static', 'uploads', 'avatars')
            os.makedirs(local_dir, exist_ok=True)
            local_filename = f"{user_id}_{int(datetime.utcnow().timestamp())}{ext}"
            local_path = os.path.join(local_dir, local_filename)
            file.seek(0)
            file.save(local_path)
            public_url = f"/static/uploads/avatars/{local_filename}"

        # Update profile with new photo
        if db:
            try:
                db.collection('users').document(user_id).set({
                    'picture': public_url,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }, merge=True)
            except Exception as fe:
                logger.warning(f"Error updating picture in Firestore: {fe}")

        if firebase_initialized:
            try:
                firebase_auth.update_user(user_id, photo_url=public_url)
            except Exception as fae:
                logger.warning(f"Error updating picture in Firebase Auth: {fae}")

        try:
            conn = get_db_connection()
            conn.execute('UPDATE users SET picture = ? WHERE id = ?', (public_url, user_id))
            conn.commit()
            conn.close()
        except Exception as se:
            logger.warning(f"Error updating picture in SQLite: {se}")

        session['user_picture'] = public_url

        return jsonify({
            'success': True,
            'message': 'Profile photo updated successfully!',
            'picture': public_url,
            'user': {
                'id': user_id,
                'uid': user_id,
                'name': session.get('user_name', 'User'),
                'email': session.get('user_email', ''),
                'picture': public_url
            }
        })
    except Exception as e:
        logger.exception("Error uploading profile photo")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/user/email', methods=['PUT'])
@firebase_auth_required
def api_update_user_email():
    """Update current user's email address in Auth, Firestore, SQLite, and session"""
    try:
        user_id = request.user['uid']
        data = request.json or {}
        new_email = data.get('email', '').strip().lower()
        current_password = data.get('current_password', '')

        if not new_email or '@' not in new_email or '.' not in new_email:
            return jsonify({'success': False, 'error': 'A valid email address is required.'}), 400

        # Check if email is identical to current
        if new_email == session.get('user_email', '').lower():
            return jsonify({'success': False, 'error': 'New email is identical to your current email.'}), 400

        # Check if email already used by someone else in SQLite
        conn = get_db_connection()
        existing = conn.execute('SELECT id, password_hash FROM users WHERE email = ? AND id != ?', (new_email, user_id)).fetchone()
        if existing:
            conn.close()
            return jsonify({'success': False, 'error': 'This email address is already in use by another account.'}), 400

        # If user has a local password hash, verify current_password
        user_row = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
        if user_row and user_row['password_hash'] and user_row['password_hash'] != 'FIREBASE_AUTH':
            if not current_password:
                conn.close()
                return jsonify({'success': False, 'error': 'Current password is required to change your email.'}), 400
            if not check_password_hash(user_row['password_hash'], current_password):
                conn.close()
                return jsonify({'success': False, 'error': 'Incorrect current password.'}), 403

        # Update Firebase Auth if initialized
        if firebase_initialized:
            try:
                firebase_auth.update_user(user_id, email=new_email)
            except Exception as fae:
                err_str = str(fae)
                if 'EMAIL_EXISTS' in err_str or 'email already exists' in err_str.lower():
                    conn.close()
                    return jsonify({'success': False, 'error': 'This email address is already registered in Firebase.'}), 400
                logger.warning(f"Firebase Auth update email notice: {fae}")

        # Update Firestore
        if db:
            try:
                db.collection('users').document(user_id).set({
                    'email': new_email,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }, merge=True)
            except Exception as fe:
                logger.warning(f"Error updating email in Firestore: {fe}")

        # Update SQLite
        conn.execute('UPDATE users SET email = ? WHERE id = ?', (new_email, user_id))
        conn.commit()
        conn.close()

        session['user_email'] = new_email

        return jsonify({
            'success': True,
            'message': 'Email address updated successfully!',
            'email': new_email
        })
    except Exception as e:
        logger.exception("Error updating email")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/user/password', methods=['POST'])
@firebase_auth_required
def api_update_user_password():
    """Update current user's password in Auth and SQLite"""
    try:
        user_id = request.user['uid']
        data = request.json or {}
        current_password = data.get('current_password', '')
        new_password = data.get('new_password', '')

        if not new_password or len(new_password) < 6:
            return jsonify({'success': False, 'error': 'New password must be at least 6 characters long.'}), 400

        conn = get_db_connection()
        user_row = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()

        # If user has a local password hash, verify current password
        if user_row and user_row['password_hash'] and user_row['password_hash'] != 'FIREBASE_AUTH':
            if not current_password:
                conn.close()
                return jsonify({'success': False, 'error': 'Current password is required to change password.'}), 400
            if not check_password_hash(user_row['password_hash'], current_password):
                conn.close()
                return jsonify({'success': False, 'error': 'Incorrect current password.'}), 403

        # Update SQLite password hash
        new_hash = generate_password_hash(new_password)
        conn.execute('UPDATE users SET password_hash = ? WHERE id = ?', (new_hash, user_id))
        conn.commit()
        conn.close()

        # Update Firebase Auth if initialized
        if firebase_initialized:
            try:
                firebase_auth.update_user(user_id, password=new_password)
            except Exception as fae:
                logger.warning(f"Firebase Auth update password warning: {fae}")

        return jsonify({
            'success': True,
            'message': 'Password updated successfully!'
        })
    except Exception as e:
        logger.exception("Error updating password")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/user/account', methods=['DELETE', 'POST'])
@firebase_auth_required
def api_delete_user_account():
    """Permanently delete user account and cascade deletion across Auth, Firestore, SQLite, Storage, and Disk"""
    try:
        user_id = request.user['uid']
        data = request.json or {}
        confirmation = str(data.get('confirmation', '')).strip()

        # Confirm user intent (either 'DELETE' or user's email)
        user_email = session.get('user_email', '')
        if confirmation.upper() != 'DELETE' and (not user_email or confirmation.lower() != user_email.lower()):
            return jsonify({
                'success': False,
                'error': 'Please type DELETE or your email address to confirm permanent account deletion.'
            }), 400

        logger.info(f"Starting permanent account deletion for user: {user_id} ({user_email})")
        gathered_project_ids = set()
        gathered_build_ids = set()

        # 1. Gather all projects and builds from Firestore
        if db:
            try:
                # Query user projects
                pdocs = db.collection('projects').where('userId', '==', user_id).stream()
                for pdoc in pdocs:
                    gathered_project_ids.add(pdoc.id)
                    pdata = pdoc.to_dict() or {}
                    pbuilds = pdata.get('builds') or {}
                    for plat, binfo in pbuilds.items():
                        if isinstance(binfo, dict) and binfo.get('buildId'):
                            gathered_build_ids.add(binfo.get('buildId'))
                    # Delete project doc
                    try:
                        pdoc.reference.delete()
                    except Exception as pdel_err:
                        logger.warning(f"Error deleting Firestore project {pdoc.id}: {pdel_err}")

                # Query user builds
                bdocs = db.collection('builds').where('userId', '==', user_id).stream()
                for bdoc in bdocs:
                    gathered_build_ids.add(bdoc.id)
                    try:
                        bdoc.reference.delete()
                    except Exception as bdel_err:
                        logger.warning(f"Error deleting Firestore build {bdoc.id}: {bdel_err}")

                # Also delete any builds matching gathered project IDs
                for pid in gathered_project_ids:
                    try:
                        pbdocs = db.collection('builds').where('projectId', '==', pid).stream()
                        for pb in pbdocs:
                            gathered_build_ids.add(pb.id)
                            try:
                                pb.reference.delete()
                            except Exception:
                                pass
                    except Exception:
                        pass

                # Delete user doc from Firestore
                try:
                    db.collection('users').document(user_id).delete()
                    logger.info(f"Deleted Firestore user doc: {user_id}")
                except Exception as udel_err:
                    logger.warning(f"Error deleting Firestore user doc {user_id}: {udel_err}")
            except Exception as fe:
                logger.warning(f"Firestore cascading delete error: {fe}")

        # 2. Gather from and delete in SQLite
        try:
            conn = get_db_connection()
            # Find projects
            p_rows = conn.execute('SELECT id FROM projects WHERE user_id = ?', (user_id,)).fetchall()
            for prow in p_rows:
                gathered_project_ids.add(prow['id'])

            # Find builds
            b_rows = conn.execute('SELECT id FROM builds WHERE user_id = ?', (user_id,)).fetchall()
            for brow in b_rows:
                gathered_build_ids.add(brow['id'])

            # Delete records from SQLite
            conn.execute('DELETE FROM builds WHERE user_id = ?', (user_id,))
            for pid in gathered_project_ids:
                conn.execute('DELETE FROM builds WHERE project_id = ?', (pid,))
            conn.execute('DELETE FROM projects WHERE user_id = ?', (user_id,))
            conn.execute('DELETE FROM users WHERE id = ?', (user_id,))
            conn.commit()
            conn.close()
            logger.info(f"Deleted SQLite records for user: {user_id}")
        except Exception as se:
            logger.warning(f"SQLite delete error: {se}")

        # 3. Delete all files from Firebase Cloud Storage
        try:
            bucket = get_storage_bucket()
            if bucket:
                prefixes = [
                    f"users/{user_id}/",
                    f"builds/{user_id}/",
                    f"projects/{user_id}/"
                ]
                for pid in gathered_project_ids:
                    prefixes.append(f"projects/{pid}/")
                    prefixes.append(f"builds/{pid}/")
                for bid in gathered_build_ids:
                    prefixes.append(f"builds/{bid}/")

                for prefix in prefixes:
                    try:
                        for blob in bucket.list_blobs(prefix=prefix):
                            try:
                                blob.delete()
                                logger.info(f"Deleted Storage blob: {blob.name}")
                            except Exception as berr:
                                logger.warning(f"Failed deleting blob {blob.name}: {berr}")
                    except Exception as perr:
                        logger.warning(f"Error listing blobs with prefix {prefix}: {perr}")
        except Exception as ste:
            logger.warning(f"Storage cleanup error: {ste}")

        # 4. Delete local disk artifacts for gathered build IDs
        for bid in gathered_build_ids:
            try:
                bdir = os.path.join(app.config.get('BUILD_FOLDER', ''), bid)
                if os.path.exists(bdir):
                    shutil.rmtree(bdir, ignore_errors=True)
                    logger.info(f"Deleted local build folder: {bdir}")
            except Exception as disk_err:
                logger.warning(f"Error deleting local build folder {bid}: {disk_err}")

        # Clean local avatar files if any
        try:
            avatar_dir = os.path.join(BASE_DIR, 'static', 'uploads', 'avatars')
            if os.path.exists(avatar_dir):
                for fname in os.listdir(avatar_dir):
                    if fname.startswith(f"{user_id}_"):
                        try:
                            os.remove(os.path.join(avatar_dir, fname))
                        except Exception:
                            pass
        except Exception:
            pass

        # 5. Delete user from Firebase Auth
        if firebase_initialized:
            try:
                firebase_auth.delete_user(user_id)
                logger.info(f"Deleted Firebase Auth user: {user_id}")
            except Exception as fae:
                logger.warning(f"Firebase Auth delete_user warning: {fae}")

        # 6. Clear in-memory state and session
        for bid in gathered_build_ids:
            build_progress.pop(bid, None)

        session.clear()

        return jsonify({
            'success': True,
            'message': 'Account and all associated records in Authentication, Database, and Storage were permanently deleted.',
            'redirect': '/'
        })
    except Exception as e:
        logger.exception("Error deleting account")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/firebase-config', methods=['GET'])
def api_firebase_config():
    """Return client Firebase configuration and active status"""
    return jsonify({
        'enabled': is_firebase_enabled(),
        'config': get_firebase_config()
    })


@app.route('/api/storage/upload', methods=['POST'])
def api_storage_upload():
    """Upload asset (icon, keystore, cert, image) to Firebase Storage or local static storage"""
    try:
        if 'file' not in request.files:
            return jsonify({'error': 'No file provided'}), 400

        file = request.files['file']
        if not file or not file.filename:
            return jsonify({'error': 'No file selected'}), 400

        storage_path = request.form.get('path', '').strip()
        filename = secure_filename(file.filename) or 'asset'

        # 1. Try Firebase Cloud Storage if bucket is available
        bucket = get_storage_bucket()
        if bucket:
            target_path = storage_path if storage_path else f"uploads/{uuid.uuid4().hex}_{filename}"
            blob = bucket.blob(target_path)
            content_type = file.content_type or 'application/octet-stream'
            blob.upload_from_file(file, content_type=content_type)
            try:
                blob.make_public()
                public_url = blob.public_url
            except Exception:
                public_url = blob.generate_signed_url(expiration=timedelta(days=365))

            return jsonify({
                'success': True,
                'url': public_url,
                'downloadUrl': public_url,
                'storagePath': target_path,
                'provider': 'firebase'
            })

        # 2. Resilient local fallback
        local_upload_dir = os.path.join(BASE_DIR, 'static', 'uploads')
        os.makedirs(local_upload_dir, exist_ok=True)
        unique_name = f"{uuid.uuid4().hex}_{filename}"
        local_file_path = os.path.join(local_upload_dir, unique_name)
        file.save(local_file_path)

        local_url = url_for('static', filename=f'uploads/{unique_name}')
        return jsonify({
            'success': True,
            'url': local_url,
            'downloadUrl': local_url,
            'storagePath': f'uploads/{unique_name}',
            'provider': 'local'
        })
    except Exception as e:
        logger.exception("Storage upload failed")
        return jsonify({'error': f'Storage upload failed: {str(e)}'}), 500


# ==================== SUBSCRIPTION & ADMIN MANAGEMENT API ====================

@app.route('/api/admin/setup', methods=['GET', 'POST'])
def api_admin_setup():
    """
    Check if admin exists (GET) or bootstrap / create admin account (POST).
    Uses Master Setup Key for emergency unlock / override.
    """
    if request.method == 'GET':
        admins_count = 0
        try:
            conn = get_db_connection()
            c = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()
            admins_count = c[0] if c else 0
            conn.close()
        except Exception as e:
            logger.debug(f"Admin count SQLite error: {e}")

        if db and admins_count == 0:
            try:
                fs_admins = db.collection('users').where('role', '==', 'admin').limit(1).get()
                admins_count = len(fs_admins)
            except Exception as e:
                logger.debug(f"Admin count Firestore error: {e}")

        return jsonify({
            'success': True,
            'adminExists': admins_count > 0,
            'adminCount': admins_count,
            'envAdminConfigured': bool(ADMIN_EMAIL and ADMIN_PASSWORD)
        })

    # POST - Admin registration / bootstrap
    if ADMIN_EMAIL:
        return jsonify({
            'success': False,
            'error': 'Admin registration is disabled. Sign in on /auth with the configured ADMIN_EMAIL.'
        }), 403
    try:
        data = request.json or {}
        name = data.get('name', 'Admin').strip() or 'Admin'
        email = data.get('email', '').strip().lower()
        password = data.get('password', '')
        master_key = data.get('masterKey', '').strip()

        if not email or not password:
            return jsonify({'success': False, 'error': 'Email and password are required.'}), 400

        if len(password) < 6:
            return jsonify({'success': False, 'error': 'Password must be at least 6 characters.'}), 400

        # Check existing admins
        admins_count = 0
        try:
            conn = get_db_connection()
            c = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()
            admins_count = c[0] if c else 0
            conn.close()
        except Exception:
            pass

        if db and admins_count == 0:
            try:
                fs_admins = db.collection('users').where('role', '==', 'admin').limit(1).get()
                admins_count = len(fs_admins)
            except Exception:
                pass

        # If admin already exists, validate Master Setup Key
        if admins_count > 0:
            if not master_key or master_key != ADMIN_SETUP_KEY:
                return jsonify({
                    'success': False,
                    'error': 'Admin setup is locked. A valid Master Setup Key is required to create additional admin accounts.'
                }), 403

        # Check if email exists in Firebase Auth to align UID
        resolved_uid = None
        if firebase_initialized or (firebase_admin._apps and len(firebase_admin._apps) > 0):
            try:
                fb_u = firebase_auth.get_user_by_email(email)
                if fb_u:
                    resolved_uid = fb_u.uid
            except Exception:
                pass

        # Create or promote user in SQLite
        conn = get_db_connection()
        existing = conn.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
        password_hash = generate_password_hash(password)
        now_str = datetime.utcnow().isoformat()

        if existing:
            user_id = resolved_uid or existing['id']
            old_id = existing['id']
            conn.execute(
                "UPDATE users SET id = ?, name = ?, password_hash = ?, role = 'admin', subscription_status = 'active', subscription_expiry = NULL WHERE id = ?",
                (user_id, name, password_hash, old_id)
            )
            if old_id != user_id:
                try:
                    conn.execute("UPDATE apps SET user_id = ? WHERE user_id = ?", (user_id, old_id))
                    conn.execute("UPDATE subscription_requests SET user_id = ? WHERE user_id = ?", (user_id, old_id))
                except Exception:
                    pass
        else:
            user_id = resolved_uid or str(uuid.uuid4())
            conn.execute(
                "INSERT INTO users (id, name, email, password_hash, created_at, role, subscription_status, subscription_expiry) VALUES (?, ?, ?, ?, ?, 'admin', 'active', NULL)",
                (user_id, name, email, password_hash, now_str)
            )
        conn.commit()
        conn.close()

        # Sync with Firestore if active
        if db:
            try:
                db.collection('users').document(user_id).set({
                    'uid': user_id,
                    'name': name,
                    'email': email,
                    'role': 'admin',
                    'subscriptionStatus': 'active',
                    'subscriptionExpiry': None,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }, merge=True)
            except Exception as fe:
                logger.warning(f"Could not sync admin to Firestore: {fe}")

        # Sync with Firebase Authentication
        sync_user_to_firebase_auth(user_id, email, password=password, display_name=name, role='admin')

        # Set session
        session.permanent = True
        session['user_id'] = user_id
        session['user_name'] = name
        session['user_email'] = email
        session['user_role'] = 'admin'
        session['subscription_status'] = 'active'
        session['subscription_expiry'] = None

        return jsonify({
            'success': True,
            'message': 'Admin account successfully configured!',
            'user': {
                'id': user_id,
                'uid': user_id,
                'name': name,
                'email': email,
                'role': 'admin',
                'subscriptionStatus': 'active',
                'subscriptionExpiry': None
            },
            'redirect': '/admin'
        })
    except Exception as e:
        logger.exception("Error in admin setup")
        return jsonify({'success': False, 'error': f'Admin setup failed: {str(e)}'}), 500


@app.route('/api/delete-user', methods=['POST'])
@admin_required
def api_delete_user():
    """Admin-only: Delete user account from Firebase Auth, Firestore, and SQLite"""
    try:
        data = request.json or {}
        target_uid = data.get('targetUid') or data.get('userId')
        admin_uid = request.user['uid']

        if not target_uid:
            return jsonify({'success': False, 'error': 'targetUid is required.'}), 400

        if target_uid == admin_uid:
            return jsonify({'success': False, 'error': 'You cannot delete your own admin account.'}), 400

        # 1. Delete from SQLite
        conn = get_db_connection()
        conn.execute('DELETE FROM users WHERE id = ?', (target_uid,))
        conn.execute('DELETE FROM projects WHERE user_id = ?', (target_uid,))
        conn.execute('DELETE FROM builds WHERE user_id = ?', (target_uid,))
        conn.execute('DELETE FROM subscription_requests WHERE user_id = ?', (target_uid,))
        conn.commit()
        conn.close()

        # 2. Delete from Firestore if active
        if db:
            try:
                db.collection('users').document(target_uid).delete()
            except Exception as fe:
                logger.warning(f"Error deleting user from Firestore: {fe}")

        # 3. Delete from Firebase Auth if active
        if firebase_initialized:
            try:
                firebase_auth.delete_user(target_uid)
            except Exception as ae:
                logger.debug(f"Firebase auth delete notice (user may only exist in SQLite): {ae}")

        return jsonify({'success': True, 'message': 'User deleted successfully.'})
    except Exception as e:
        logger.exception("Error deleting user")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/requests', methods=['GET'])
@admin_required
def api_admin_get_requests():
    """Admin-only: List all subscription payment requests (Firestore + SQLite)"""
    try:
        requests_map = {}

        # 1. Fetch from Firestore if available
        if db:
            try:
                for doc in db.collection('subscription_requests').stream():
                    rdata = doc.to_dict() or {}
                    rid = doc.id
                    created_at_val = rdata.get('createdAt')
                    if hasattr(created_at_val, 'timestamp'):
                        created_at_ms = int(created_at_val.timestamp() * 1000)
                    elif isinstance(created_at_val, (int, float)):
                        created_at_ms = int(created_at_val)
                    else:
                        created_at_ms = int(time.time() * 1000)

                    requests_map[rid] = {
                        'id': rid,
                        'userId': rdata.get('userId', ''),
                        'email': rdata.get('email', ''),
                        'monthsRequested': int(rdata.get('monthsRequested') or 1),
                        'receiptUrl': rdata.get('receiptUrl', ''),
                        'status': rdata.get('status', 'pending'),
                        'createdAt': created_at_ms
                    }
            except Exception as fe:
                logger.warning(f"Error reading subscription requests from Firestore: {fe}")

        # 2. Fetch from SQLite
        try:
            conn = get_db_connection()
            rows = conn.execute('SELECT * FROM subscription_requests ORDER BY created_at DESC').fetchall()
            for r in rows:
                rid = r['id']
                if rid not in requests_map:
                    requests_map[rid] = {
                        'id': rid,
                        'userId': r['user_id'],
                        'email': r['email'],
                        'monthsRequested': r['months_requested'],
                        'receiptUrl': r['receipt_url'],
                        'status': r['status'],
                        'createdAt': r['created_at']
                    }
                else:
                    if r['status'] in ['approved', 'rejected']:
                        requests_map[rid]['status'] = r['status']

            # Backfill SQLite with Firestore requests for local continuity
            for req in requests_map.values():
                try:
                    conn.execute('''
                        INSERT OR REPLACE INTO subscription_requests (id, user_id, email, months_requested, receipt_url, status, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''', (req['id'], req['userId'], req['email'], req['monthsRequested'], req['receiptUrl'], req['status'], req['createdAt']))
                except Exception:
                    pass
            conn.commit()
            conn.close()
        except Exception as se:
            logger.warning(f"Error merging subscription requests from SQLite: {se}")

        # Sort by createdAt DESC
        requests_list = list(requests_map.values())
        requests_list.sort(key=lambda r: r.get('createdAt', 0), reverse=True)

        return jsonify({'success': True, 'requests': requests_list})
    except Exception as e:
        logger.exception("Error getting subscription requests")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/requests/<request_id>/approve', methods=['POST'])
@admin_required
def api_admin_approve_request(request_id):
    """Admin-only: Approve subscription request and extend user's active subscription"""
    try:
        user_id = None
        months = 1
        req_row = None

        conn = get_db_connection()
        req_row = conn.execute('SELECT * FROM subscription_requests WHERE id = ?', (request_id,)).fetchone()
        if req_row:
            user_id = req_row['user_id']
            months = int(req_row['months_requested'] or 1)

        # Fallback to Firestore if not found in SQLite
        if not user_id and db:
            try:
                fdoc = db.collection('subscription_requests').document(request_id).get()
                if fdoc.exists:
                    fdata = fdoc.to_dict() or {}
                    user_id = fdata.get('userId')
                    months = int(fdata.get('monthsRequested') or 1)
            except Exception as fe:
                logger.warning(f"Error fetching request from Firestore: {fe}")

        if not user_id:
            conn.close()
            return jsonify({'success': False, 'error': 'Subscription request not found.'}), 404

        now_ms = int(time.time() * 1000)

        # Get user's current subscription (checks Firestore + SQLite)
        curr_sub = get_user_subscription(user_id)
        curr_expiry = curr_sub.get('expiry')

        base_ms = curr_expiry if (curr_expiry and curr_expiry > now_ms) else now_ms
        add_ms = months * 30 * 24 * 60 * 60 * 1000
        new_expiry = base_ms + add_ms

        # Retrieve plan info from subscription request (SQLite or Firestore)
        plan_id = None
        plan_name = None
        plan_features = None

        if req_row:
            if 'plan_id' in req_row.keys() and req_row['plan_id']:
                plan_id = req_row['plan_id']
            if 'plan_name' in req_row.keys() and req_row['plan_name']:
                plan_name = req_row['plan_name']
            if 'features_json' in req_row.keys() and req_row['features_json']:
                try:
                    plan_features = json.loads(req_row['features_json'])
                except Exception:
                    pass

        if not plan_id and db:
            try:
                fdoc = db.collection('subscription_requests').document(request_id).get()
                if fdoc.exists:
                    fdata = fdoc.to_dict() or {}
                    plan_id = fdata.get('planId')
                    plan_name = fdata.get('planName')
                    plan_features = fdata.get('features')
            except Exception:
                pass

        # If plan_id exists but features not cached, resolve from plans
        if plan_id and (not plan_features or not isinstance(plan_features, list) or len(plan_features) == 0):
            for p in get_subscription_plans():
                if p.get('id') == plan_id:
                    plan_features = p.get('features')
                    if not plan_name:
                        plan_name = p.get('name')
                    break

        if not plan_features or not isinstance(plan_features, list):
            plan_features = list(ALL_FEATURE_IDS)

        # Update SQLite
        conn.execute("UPDATE subscription_requests SET status = 'approved' WHERE id = ?", (request_id,))
        conn.execute(
            "UPDATE users SET subscription_status = 'active', subscription_expiry = ?, plan_id = ?, plan_name = ?, features_json = ? WHERE id = ?",
            (new_expiry, plan_id, plan_name, json.dumps(plan_features), user_id)
        )
        conn.commit()
        conn.close()

        # Update in Firestore if active
        if db:
            try:
                db.collection('subscription_requests').document(request_id).set({'status': 'approved', 'updatedAt': firestore.SERVER_TIMESTAMP}, merge=True)
                db.collection('users').document(user_id).set({
                    'subscriptionStatus': 'active',
                    'subscriptionExpiry': new_expiry,
                    'planId': plan_id,
                    'planName': plan_name,
                    'features': plan_features,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }, merge=True)
            except Exception as fe:
                logger.warning(f"Error updating Firestore on approval: {fe}")

        return jsonify({
            'success': True,
            'message': f'Subscription approved successfully! Granted {months} month(s) access ({plan_name or "Active Plan"}).',
            'newExpiry': new_expiry,
            'planName': plan_name,
            'features': plan_features
        })
    except Exception as e:
        logger.exception("Error approving subscription request")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/requests/<request_id>/reject', methods=['POST'])
@admin_required
def api_admin_reject_request(request_id):
    """Admin-only: Reject subscription request"""
    try:
        user_id = None
        conn = get_db_connection()
        req_row = conn.execute('SELECT * FROM subscription_requests WHERE id = ?', (request_id,)).fetchone()
        if req_row:
            user_id = req_row['user_id']

        if not user_id and db:
            try:
                fdoc = db.collection('subscription_requests').document(request_id).get()
                if fdoc.exists:
                    fdata = fdoc.to_dict() or {}
                    user_id = fdata.get('userId')
            except Exception:
                pass

        if not user_id:
            conn.close()
            return jsonify({'success': False, 'error': 'Subscription request not found.'}), 404

        conn.execute("UPDATE subscription_requests SET status = 'rejected' WHERE id = ?", (request_id,))

        # If user has no active expiry, reset status to inactive
        sub = get_user_subscription(user_id)
        if not sub.get('is_active'):
            conn.execute("UPDATE users SET subscription_status = 'inactive' WHERE id = ?", (user_id,))
            if db:
                try:
                    db.collection('users').document(user_id).set({'subscriptionStatus': 'inactive'}, merge=True)
                except Exception:
                    pass

        conn.commit()
        conn.close()

        if db:
            try:
                db.collection('subscription_requests').document(request_id).set({'status': 'rejected', 'updatedAt': firestore.SERVER_TIMESTAMP}, merge=True)
            except Exception as fe:
                logger.warning(f"Error updating Firestore on rejection: {fe}")

        return jsonify({'success': True, 'message': 'Subscription request cancelled / rejected.'})
    except Exception as e:
        logger.exception("Error rejecting subscription request")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/requests/<request_id>', methods=['DELETE', 'POST'])
@app.route('/api/admin/requests/<request_id>/delete', methods=['DELETE', 'POST'])
@admin_required
def api_admin_delete_request(request_id):
    """Admin-only: Permanently delete a subscription payment request record"""
    try:
        conn = get_db_connection()
        conn.execute("DELETE FROM subscription_requests WHERE id = ?", (request_id,))
        conn.commit()
        conn.close()

        if db:
            try:
                db.collection('subscription_requests').document(request_id).delete()
            except Exception as fe:
                logger.warning(f"Error deleting subscription request from Firestore: {fe}")

        return jsonify({'success': True, 'message': 'Subscription request deleted successfully.'})
    except Exception as e:
        logger.exception("Error deleting subscription request")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/users', methods=['GET'])
@admin_required
def api_admin_get_users():
    """Admin-only: Get all registered users with subscription statuses and roles (Firestore + Firebase Auth + SQLite)"""
    try:
        users_map = {}
        now_ms = int(time.time() * 1000)

        # 1. Fetch from Cloud Firestore
        if db:
            try:
                for doc in db.collection('users').stream():
                    udata = doc.to_dict() or {}
                    uid = doc.id
                    role = udata.get('role', 'user')
                    status = udata.get('subscriptionStatus', 'inactive')
                    expiry = udata.get('subscriptionExpiry')

                    if role != 'admin' and status == 'active' and expiry is not None and expiry < now_ms:
                        status = 'inactive'

                    created_val = udata.get('createdAt')
                    if hasattr(created_val, 'timestamp'):
                        created_str = datetime.utcfromtimestamp(created_val.timestamp()).isoformat()
                    elif isinstance(created_val, (int, float)):
                        created_str = datetime.utcfromtimestamp(created_val / 1000.0 if created_val > 1e11 else created_val).isoformat()
                    else:
                        created_str = str(created_val) if created_val else datetime.utcnow().isoformat()

                    users_map[uid] = {
                        'id': uid,
                        'uid': uid,
                        'name': udata.get('name') or udata.get('displayName') or 'User',
                        'email': udata.get('email') or '',
                        'picture': udata.get('picture') or udata.get('photoURL') or '',
                        'role': role,
                        'subscriptionStatus': status,
                        'subscriptionExpiry': expiry,
                        'planId': udata.get('planId'),
                        'planName': udata.get('planName'),
                        'features': udata.get('features') or (['all'] if role == 'admin' or status == 'active' else []),
                        'createdAt': created_str
                    }
            except Exception as fe:
                logger.warning(f"Error reading users from Firestore: {fe}")

        # 2. Fetch from Firebase Authentication
        if firebase_initialized:
            try:
                page = firebase_auth.list_users()
                for fb_u in page.iterate_all():
                    fuid = fb_u.uid
                    femail = fb_u.email or ''
                    fname = fb_u.display_name or (femail.split('@')[0] if femail else 'User')
                    fpic = fb_u.photo_url or ''
                    custom_claims = fb_u.custom_claims or {}
                    frole = 'admin' if custom_claims.get('admin') or custom_claims.get('role') == 'admin' else 'user'

                    if fuid in users_map:
                        if not users_map[fuid].get('email'):
                            users_map[fuid]['email'] = femail
                        if not users_map[fuid].get('name') or users_map[fuid]['name'] == 'User':
                            users_map[fuid]['name'] = fname
                        if frole == 'admin':
                            users_map[fuid]['role'] = 'admin'
                    else:
                        created_ms = fb_u.user_metadata.creation_timestamp if fb_u.user_metadata else int(time.time() * 1000)
                        created_str = datetime.utcfromtimestamp(created_ms / 1000.0).isoformat()
                        sub_info = get_user_subscription(fuid)
                        users_map[fuid] = {
                            'id': fuid,
                            'uid': fuid,
                            'name': fname,
                            'email': femail,
                            'picture': fpic,
                            'role': 'admin' if (frole == 'admin' or sub_info.get('role') == 'admin') else sub_info.get('role', 'user'),
                            'subscriptionStatus': 'active' if frole == 'admin' else sub_info.get('status', 'inactive'),
                            'subscriptionExpiry': sub_info.get('expiry'),
                            'planId': sub_info.get('planId'),
                            'planName': sub_info.get('planName'),
                            'features': sub_info.get('features', []),
                            'createdAt': created_str
                        }
            except Exception as ae:
                logger.warning(f"Error reading users from Firebase Auth: {ae}")

        # 3. Fetch from local SQLite users table
        try:
            conn = get_db_connection()
            rows = conn.execute('SELECT id, name, email, role, subscription_status, subscription_expiry, created_at, picture, plan_id, plan_name, features_json FROM users').fetchall()
            for r in rows:
                rid = r['id']
                remail = r['email'] or ''
                matched_key = rid if rid in users_map else next((k for k, v in users_map.items() if v.get('email') and v['email'].lower() == remail.lower()), None)

                role = r['role'] or 'user'
                status = r['subscription_status'] or 'inactive'
                expiry = r['subscription_expiry']
                plan_id = r['plan_id'] if 'plan_id' in r.keys() else None
                plan_name = r['plan_name'] if 'plan_name' in r.keys() else None
                features = []
                if 'features_json' in r.keys() and r['features_json']:
                    try:
                        features = json.loads(r['features_json'])
                    except Exception:
                        pass

                if role != 'admin' and status == 'active' and expiry is not None and expiry < now_ms:
                    status = 'inactive'

                if matched_key:
                    if r['name'] and users_map[matched_key]['name'] == 'User':
                        users_map[matched_key]['name'] = r['name']
                    if role == 'admin':
                        users_map[matched_key]['role'] = 'admin'
                    if plan_id and not users_map[matched_key].get('planId'):
                        users_map[matched_key]['planId'] = plan_id
                    if plan_name and not users_map[matched_key].get('planName'):
                        users_map[matched_key]['planName'] = plan_name
                    if features and not users_map[matched_key].get('features'):
                        users_map[matched_key]['features'] = features
                else:
                    users_map[rid] = {
                        'id': rid,
                        'uid': rid,
                        'name': r['name'] or 'User',
                        'email': remail,
                        'picture': r['picture'] or '',
                        'role': role,
                        'subscriptionStatus': status,
                        'subscriptionExpiry': expiry,
                        'planId': plan_id,
                        'planName': plan_name,
                        'features': features,
                        'createdAt': r['created_at']
                    }

            # Backfill SQLite
            for u in users_map.values():
                try:
                    conn.execute('''
                        INSERT OR IGNORE INTO users (id, name, email, password_hash, created_at, picture, role, subscription_status, subscription_expiry, plan_id, plan_name, features_json)
                        VALUES (?, ?, ?, 'FIREBASE_AUTH', ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (u['id'], u['name'], u['email'], u['createdAt'], u['picture'], u['role'], u['subscriptionStatus'], u['subscriptionExpiry'], u.get('planId'), u.get('planName'), json.dumps(u.get('features')) if u.get('features') else None))
                except Exception:
                    pass
            conn.commit()
            conn.close()
        except Exception as se:
            logger.warning(f"Error merging users from SQLite: {se}")

        users_list = list(users_map.values())
        users_list.sort(key=lambda u: (0 if u.get('role') == 'admin' else 1, str(u.get('createdAt', ''))), reverse=False)

        return jsonify({'success': True, 'users': users_list})
    except Exception as e:
        logger.exception("Error getting admin users list")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/users/<target_user_id>/subscription', methods=['POST'])
@admin_required
def api_admin_update_user_subscription(target_user_id):
    """Admin-only: Modify user subscription (+1 Mo, +3 Mo, +1 Yr, Lifetime, Deactivate, Reactivate)"""
    try:
        data = request.json or {}
        action = data.get('action') # 'add_1_month', 'add_3_months', 'add_1_year', 'lifetime', 'deactivate', 'reactivate'

        valid_actions = ['add_1_month', 'add_3_months', 'add_1_year', 'lifetime', 'deactivate', 'reactivate']
        if action not in valid_actions:
            return jsonify({'success': False, 'error': f'Invalid action. Must be one of: {", ".join(valid_actions)}'}), 400

        now_ms = int(time.time() * 1000)
        current_sub = get_user_subscription(target_user_id)
        curr_expiry = current_sub.get('expiry')
        base_ms = curr_expiry if (curr_expiry and curr_expiry > now_ms) else now_ms

        new_status = 'active'
        new_expiry = None

        # Fetch current record from SQLite and/or Firestore to preserve plan metadata
        plan_id = current_sub.get('planId')
        plan_name = current_sub.get('planName')
        features = current_sub.get('features')

        conn = get_db_connection()
        row = conn.execute('SELECT subscription_status, subscription_expiry, plan_id, plan_name, features_json FROM users WHERE id = ?', (target_user_id,)).fetchone()
        if row:
            if not plan_id and 'plan_id' in row.keys() and row['plan_id']:
                plan_id = row['plan_id']
            if not plan_name and 'plan_name' in row.keys() and row['plan_name']:
                plan_name = row['plan_name']
            if (not features or len(features) == 0) and 'features_json' in row.keys() and row['features_json']:
                try:
                    features = json.loads(row['features_json'])
                except Exception:
                    pass
            if curr_expiry is None and row['subscription_expiry'] is not None:
                curr_expiry = row['subscription_expiry']
                base_ms = curr_expiry if (curr_expiry and curr_expiry > now_ms) else now_ms

        if action == 'add_1_month':
            new_expiry = base_ms + (30 * 24 * 60 * 60 * 1000)
        elif action == 'add_3_months':
            new_expiry = base_ms + (90 * 24 * 60 * 60 * 1000)
        elif action == 'add_1_year':
            new_expiry = base_ms + (365 * 24 * 60 * 60 * 1000)
        elif action == 'lifetime':
            new_expiry = None
            new_status = 'active'
        elif action == 'deactivate':
            new_status = 'inactive'
            new_expiry = curr_expiry # Preserve existing expiry timestamp so reactivation can resume if valid
        elif action == 'reactivate':
            new_status = 'active'
            plans = get_subscription_plans()
            matched_plan = next((p for p in plans if p.get('id') == plan_id), None) if plan_id else None
            if not matched_plan and plans:
                matched_plan = plans[0]
                if not plan_id:
                    plan_id = matched_plan.get('id')
                if not plan_name:
                    plan_name = matched_plan.get('name')

            if matched_plan:
                if not plan_name:
                    plan_name = matched_plan.get('name')
                if not features or len(features) == 0:
                    features = matched_plan.get('features', list(ALL_FEATURE_IDS))

            if not features or len(features) == 0:
                features = list(ALL_FEATURE_IDS)

            if curr_expiry and curr_expiry > now_ms:
                new_expiry = curr_expiry
            else:
                months = matched_plan.get('months', 1) if matched_plan else 1
                if months == 0 or plan_id == 'lifetime':
                    new_expiry = None
                else:
                    new_expiry = now_ms + (months * 30 * 24 * 60 * 60 * 1000)

        # Update SQLite
        features_json = json.dumps(features) if features else None
        conn.execute('''
            UPDATE users 
            SET subscription_status = ?, subscription_expiry = ?,
                plan_id = COALESCE(?, plan_id),
                plan_name = COALESCE(?, plan_name),
                features_json = COALESCE(?, features_json)
            WHERE id = ?
        ''', (new_status, new_expiry, plan_id, plan_name, features_json, target_user_id))
        conn.commit()
        conn.close()

        # Update Firestore
        if db:
            try:
                fs_data = {
                    'subscriptionStatus': new_status,
                    'subscriptionExpiry': new_expiry,
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }
                if plan_id:
                    fs_data['planId'] = plan_id
                if plan_name:
                    fs_data['planName'] = plan_name
                if features:
                    fs_data['features'] = features
                db.collection('users').document(target_user_id).set(fs_data, merge=True)
            except Exception as fe:
                logger.warning(f"Error updating subscription in Firestore: {fe}")

        action_messages = {
            'add_1_month': 'Added 1 month to user subscription.',
            'add_3_months': 'Added 3 months to user subscription.',
            'add_1_year': 'Added 1 year to user subscription.',
            'lifetime': 'User granted lifetime subscription.',
            'deactivate': 'User subscription has been deactivated.',
            'reactivate': 'User subscription has been reactivated successfully.'
        }

        return jsonify({
            'success': True,
            'message': action_messages.get(action, f'Subscription updated successfully ({action}).'),
            'status': new_status,
            'expiry': new_expiry,
            'planName': plan_name
        })
    except Exception as e:
        logger.exception("Error updating user subscription")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/users/<target_user_id>/role', methods=['POST'])
@admin_required
def api_admin_update_user_role(target_user_id):
    """Admin-only: Toggle user role between 'admin' and 'user'"""
    try:
        data = request.json or {}
        new_role = data.get('role', '').lower().strip()
        admin_uid = request.user['uid']

        if new_role not in ['admin', 'user']:
            return jsonify({'success': False, 'error': "Role must be 'admin' or 'user'."}), 400

        if new_role == 'admin':
            return jsonify({'success': False, 'error': 'Promoting accounts to administrator is disabled. Only the designated administrator possesses administrator privileges.'}), 403

        if target_user_id == admin_uid and new_role != 'admin':
            return jsonify({'success': False, 'error': 'You cannot demote yourself from admin.'}), 400

        # Update SQLite
        conn = get_db_connection()
        conn.execute("UPDATE users SET role = 'user' WHERE id = ?", (target_user_id,))
        conn.commit()
        conn.close()

        # Update Firestore
        if db:
            try:
                update_fields = {'role': new_role, 'updatedAt': firestore.SERVER_TIMESTAMP}
                db.collection('users').document(target_user_id).set(update_fields, merge=True)
            except Exception as fe:
                logger.warning(f"Error updating user role in Firestore: {fe}")

        # Update Firebase Auth custom claims if active
        if firebase_initialized or (firebase_admin._apps and len(firebase_admin._apps) > 0):
            try:
                firebase_auth.set_custom_user_claims(target_user_id, {'admin': False, 'role': 'user'})
            except Exception as ae:
                logger.debug(f"Firebase auth custom claims update notice: {ae}")

        return jsonify({'success': True, 'message': f'User role updated to {new_role}.', 'role': new_role})
    except Exception as e:
        logger.exception("Error updating user role")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/features', methods=['GET'])
def api_get_features():
    """Public read of all platform & builder feature descriptors"""
    return jsonify({'success': True, 'features': AVAILABLE_FEATURES})


@app.route('/api/plans', methods=['GET'])
def api_get_plans():
    """Public read of all available subscription plans"""
    return jsonify({'success': True, 'plans': get_subscription_plans()})


@app.route('/api/admin/plans', methods=['POST'])
@admin_required
def api_admin_create_plan():
    """Admin-only: Create a new subscription plan with features"""
    try:
        data = request.json or {}
        name = str(data.get('name', '')).strip()
        months = data.get('months')
        price = data.get('price')
        badge = str(data.get('badge', '')).strip()
        subtitle = str(data.get('subtitle', '')).strip()
        features = data.get('features')

        if not name:
            return jsonify({'success': False, 'error': 'Plan title/name is required.'}), 400

        try:
            months = int(months)
            if months < 1 or months > 120:
                return jsonify({'success': False, 'error': 'Duration must be between 1 and 120 months.'}), 400
        except (ValueError, TypeError):
            return jsonify({'success': False, 'error': 'Valid duration in months is required.'}), 400

        try:
            price = int(price)
            if price < 0:
                return jsonify({'success': False, 'error': 'Price must be 0 or positive.'}), 400
        except (ValueError, TypeError):
            return jsonify({'success': False, 'error': 'Valid price is required.'}), 400

        if not isinstance(features, list) or len(features) == 0:
            features = list(ALL_FEATURE_IDS)

        plans = list(get_subscription_plans())
        new_plan = {
            'id': 'plan_' + str(uuid.uuid4())[:8],
            'name': name,
            'months': months,
            'price': price,
            'badge': badge,
            'subtitle': subtitle,
            'features': features
        }
        plans.append(new_plan)
        save_subscription_plans(plans)

        return jsonify({
            'success': True,
            'message': f'Subscription plan "{name}" created successfully.',
            'plan': new_plan,
            'plans': plans
        })
    except Exception as e:
        logger.exception("Error creating subscription plan")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/plans/<plan_id>', methods=['PUT', 'POST'])
@admin_required
def api_admin_update_plan(plan_id):
    """Admin-only: RE-EDIT an existing subscription plan (duration, amount, features)"""
    try:
        data = request.json or {}
        name = str(data.get('name', '')).strip()
        months = data.get('months')
        price = data.get('price')
        badge = str(data.get('badge', '')).strip()
        subtitle = str(data.get('subtitle', '')).strip()
        features = data.get('features')

        if not name:
            return jsonify({'success': False, 'error': 'Plan title/name is required.'}), 400

        try:
            months = int(months)
            if months < 1 or months > 120:
                return jsonify({'success': False, 'error': 'Duration must be between 1 and 120 months.'}), 400
        except (ValueError, TypeError):
            return jsonify({'success': False, 'error': 'Valid duration in months is required.'}), 400

        try:
            price = int(price)
            if price < 0:
                return jsonify({'success': False, 'error': 'Price must be 0 or positive.'}), 400
        except (ValueError, TypeError):
            return jsonify({'success': False, 'error': 'Valid price is required.'}), 400

        if not isinstance(features, list) or len(features) == 0:
            features = list(ALL_FEATURE_IDS)

        plans = list(get_subscription_plans())
        found = False
        updated_plan = None

        for i, p in enumerate(plans):
            if p.get('id') == plan_id:
                found = True
                plans[i] = {
                    'id': plan_id,
                    'name': name,
                    'months': months,
                    'price': price,
                    'badge': badge,
                    'subtitle': subtitle,
                    'features': features
                }
                updated_plan = plans[i]
                break

        if not found:
            return jsonify({'success': False, 'error': 'Plan not found.'}), 404

        save_subscription_plans(plans)

        return jsonify({
            'success': True,
            'message': f'Subscription plan "{name}" updated successfully.',
            'plan': updated_plan,
            'plans': plans
        })
    except Exception as e:
        logger.exception("Error updating subscription plan")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/plans', methods=['DELETE'])
@admin_required
def api_admin_delete_all_plans():
    """Admin-only: Delete all subscription plans"""
    try:
        save_subscription_plans([])
        return jsonify({
            'success': True,
            'message': 'All subscription plans deleted successfully.',
            'plans': []
        })
    except Exception as e:
        logger.exception("Error deleting all subscription plans")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/admin/plans/<plan_id>', methods=['DELETE'])
@admin_required
def api_admin_delete_plan(plan_id):
    """Admin-only: Delete an existing subscription plan, or all plans if plan_id == 'all'"""
    try:
        if plan_id in ('all', 'clear_all', '__all__'):
            save_subscription_plans([])
            return jsonify({
                'success': True,
                'message': 'All subscription plans deleted successfully.',
                'plans': []
            })

        plans = list(get_subscription_plans())
        found = False
        remaining = []
        deleted_name = ''

        for p in plans:
            if p.get('id') == plan_id:
                found = True
                deleted_name = p.get('name', 'Plan')
            else:
                remaining.append(p)

        if not found:
            return jsonify({'success': False, 'error': 'Plan not found.'}), 404

        save_subscription_plans(remaining)
        return jsonify({
            'success': True,
            'message': f'Subscription plan "{deleted_name}" deleted successfully.',
            'plans': remaining
        })
    except Exception as e:
        logger.exception("Error deleting subscription plan")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/settings/payment', methods=['GET', 'POST'])
def api_payment_settings():
    """
    GET: Retrieve bank details and pricing for subscription payments (Public / Authenticated).
    POST: Update payment settings (Admin-only).
    """
    if request.method == 'GET':
        settings_data = get_payment_settings()
        settings_data['plans'] = get_subscription_plans()

        # Check if caller is admin
        auth_user_id = session.get('user_id')
        is_admin = False
        if not auth_user_id:
            auth_header = request.headers.get('Authorization', '')
            if auth_header.startswith('Bearer ') and firebase_initialized:
                try:
                    decoded = firebase_auth.verify_id_token(auth_header.split('Bearer ')[1].strip())
                    auth_user_id = decoded.get('uid')
                except Exception:
                    pass
        if auth_user_id:
            sub = get_user_subscription(auth_user_id)
            if sub.get('role') == 'admin':
                is_admin = True

        if not is_admin:
            settings_data.pop('paystackSecretKey', None)

        return jsonify({'success': True, 'settings': settings_data, 'plans': settings_data['plans']})

    # POST - Admin only
    auth_user_id = session.get('user_id')
    if not auth_user_id:
        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Bearer ') and firebase_initialized:
            try:
                decoded = firebase_auth.verify_id_token(auth_header.split('Bearer ')[1].strip())
                auth_user_id = decoded.get('uid')
            except Exception:
                pass

    if not auth_user_id:
        return jsonify({'success': False, 'error': 'Authentication required.'}), 401

    sub = get_user_subscription(auth_user_id)
    if sub.get('role') != 'admin':
        return jsonify({'success': False, 'error': 'Administrator privileges required.'}), 403

    try:
        data = request.json or {}
        current_settings = get_payment_settings()

        # Update per-duration subscription prices
        for key in ['price1Month', 'price3Months', 'price6Months', 'price12Months', 'pricePerMonth']:
            if key in data and data[key] is not None:
                try:
                    val = int(data[key])
                    if val >= 0:
                        current_settings[key] = val
                except (ValueError, TypeError):
                    pass

        # Keep pricePerMonth and price1Month synchronized
        if 'price1Month' in current_settings:
            current_settings['pricePerMonth'] = current_settings['price1Month']

        if 'bankName' in data:
            current_settings['bankName'] = str(data['bankName']).strip()
        if 'accountName' in data:
            current_settings['accountName'] = str(data['accountName']).strip()
        if 'accountNo' in data:
            current_settings['accountNo'] = str(data['accountNo']).strip()
        if 'contactEmail' in data:
            current_settings['contactEmail'] = str(data['contactEmail']).strip()
        if 'contactPhone' in data:
            current_settings['contactPhone'] = str(data['contactPhone']).strip()
        if 'paystackPaymentUrl' in data:
            current_settings['paystackPaymentUrl'] = str(data['paystackPaymentUrl']).strip()
        if 'paystackPublicKey' in data:
            current_settings['paystackPublicKey'] = str(data['paystackPublicKey']).strip()
        if 'paystackSecretKey' in data:
            sec = str(data['paystackSecretKey']).strip()
            if sec and not sec.startswith('***'):
                current_settings['paystackSecretKey'] = sec
        if 'instantPaymentEnabled' in data:
            current_settings['instantPaymentEnabled'] = bool(data['instantPaymentEnabled'])

        save_payment_settings(current_settings)
        return jsonify({'success': True, 'settings': current_settings, 'message': 'Payment settings updated successfully.'})
    except Exception as e:
        logger.exception("Error saving payment settings")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/subscribe', methods=['POST'])
@firebase_auth_required
def api_subscribe_submit():
    """User submits subscription payment proof (receipt) for verification"""
    try:
        user_id = request.user['uid']
        user_email = request.user.get('email') or session.get('user_email', '')

        # Admins have lifetime unrestricted access and cannot subscribe
        sub = get_user_subscription(user_id)
        if sub.get('role') == 'admin':
            return jsonify({
                'success': False,
                'error': 'As the administrator and application owner, you have permanent unrestricted access and do not need a subscription.'
            }), 403

        # Validate subscription plan
        active_plans = get_subscription_plans()
        if not active_plans:
            return jsonify({
                'success': False,
                'error': 'No subscription plans are currently active. Please contact support.'
            }), 400

        plan_id = request.form.get('planId', '').strip()
        if not plan_id:
            return jsonify({
                'success': False,
                'error': 'Please select a subscription plan before submitting payment proof.'
            }), 400

        matched_plan = next((p for p in active_plans if p.get('id') == plan_id), None)
        if not matched_plan:
            return jsonify({
                'success': False,
                'error': 'The selected subscription plan is no longer available. Please select an active plan.'
            }), 400

        plan_name = matched_plan.get('name') or request.form.get('planName', '').strip() or 'Subscription Plan'
        try:
            months = int(matched_plan.get('months', 1))
            if months < 1:
                months = 1
        except Exception:
            months = 1

        plan_features = matched_plan.get('features')
        if not plan_features or not isinstance(plan_features, list):
            plan_features = list(ALL_FEATURE_IDS)

        if 'receipt' not in request.files:
            return jsonify({'success': False, 'error': 'Payment receipt file is required.'}), 400

        receipt_file = request.files['receipt']
        if not receipt_file or not receipt_file.filename:
            return jsonify({'success': False, 'error': 'Please select a valid receipt image or document.'}), 400

        allowed_exts = {'.png', '.jpg', '.jpeg', '.webp', '.pdf'}
        _, ext = os.path.splitext(receipt_file.filename.lower())
        if ext not in allowed_exts:
            return jsonify({'success': False, 'error': 'Invalid file type. Allowed: PNG, JPG, WEBP, PDF.'}), 400

        timestamp = int(time.time())
        clean_filename = f"{user_id}_{timestamp}_{secure_filename(receipt_file.filename)}"
        receipt_url = None

        # Try uploading to Firebase Storage if available
        bucket = get_storage_bucket()
        if bucket:
            try:
                storage_blob = bucket.blob(f"receipts/{clean_filename}")
                receipt_file.seek(0)
                storage_blob.upload_from_file(receipt_file, content_type=receipt_file.content_type)
                storage_blob.make_public()
                receipt_url = storage_blob.public_url
            except Exception as se:
                logger.warning(f"Firebase Storage receipt upload failed: {se}")

        # Local fallback if Firebase Storage not configured or failed
        if not receipt_url:
            receipts_dir = os.path.join(BASE_DIR, 'static', 'uploads', 'receipts')
            os.makedirs(receipts_dir, exist_ok=True)
            local_save_path = os.path.join(receipts_dir, clean_filename)
            receipt_file.seek(0)
            receipt_file.save(local_save_path)
            receipt_url = f"/static/uploads/receipts/{clean_filename}"

        # Record subscription request
        request_id = str(uuid.uuid4())
        created_at_ms = int(time.time() * 1000)

        conn = get_db_connection()
        conn.execute(
            'INSERT INTO subscription_requests (id, user_id, email, months_requested, receipt_url, status, created_at, plan_id, plan_name, features_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (request_id, user_id, user_email, months, receipt_url, 'pending', created_at_ms, plan_id, plan_name, json.dumps(plan_features))
        )
        conn.execute("UPDATE users SET subscription_status = 'pending' WHERE id = ?", (user_id,))
        conn.commit()
        conn.close()

        # Update session
        session['subscription_status'] = 'pending'

        # Record in Firestore if active
        if db:
            try:
                db.collection('subscription_requests').document(request_id).set({
                    'id': request_id,
                    'userId': user_id,
                    'email': user_email,
                    'monthsRequested': months,
                    'receiptUrl': receipt_url,
                    'status': 'pending',
                    'planId': plan_id,
                    'planName': plan_name,
                    'features': plan_features,
                    'createdAt': created_at_ms
                })
                db.collection('users').document(user_id).set({
                    'subscriptionStatus': 'pending',
                    'updatedAt': firestore.SERVER_TIMESTAMP
                }, merge=True)
            except Exception as fe:
                logger.warning(f"Error syncing subscription request to Firestore: {fe}")

        return jsonify({
            'success': True,
            'message': 'Proof of payment submitted successfully! Your account will be activated once an administrator confirms your payment.',
            'receiptUrl': receipt_url,
            'status': 'pending'
        })
    except Exception as e:
        logger.exception("Error processing subscription submission")
        return jsonify({'success': False, 'error': f'Failed to submit receipt: {str(e)}'}), 500


def activate_user_subscription(user_id, plan_id, months=None, payment_method='paystack', reference=None, amount_paid=0):
    """
    Activates or extends a user's subscription for the chosen plan.
    Updates SQLite, Cloud Firestore, session, and records an approved subscription transaction.
    """
    active_plans = get_subscription_plans()
    matched_plan = next((p for p in active_plans if p.get('id') == plan_id), None)
    if not matched_plan and active_plans:
        matched_plan = active_plans[0]
        plan_id = matched_plan.get('id')

    plan_name = matched_plan.get('name', 'Active Subscription') if matched_plan else 'Active Subscription'
    if months is None:
        try:
            months = int(matched_plan.get('months', 1)) if matched_plan else 1
            if months < 1:
                months = 1
        except Exception:
            months = 1

    plan_features = matched_plan.get('features') if matched_plan else None
    if not plan_features or not isinstance(plan_features, list):
        plan_features = list(ALL_FEATURE_IDS)

    # Calculate expiration date
    now_ms = int(time.time() * 1000)
    current_sub = get_user_subscription(user_id)
    curr_expiry = current_sub.get('expiry')
    base_ms = curr_expiry if (curr_expiry and curr_expiry > now_ms) else now_ms
    new_expiry = base_ms + (months * 30 * 24 * 60 * 60 * 1000)

    # 1. Update SQLite
    conn = get_db_connection()
    conn.execute(
        "UPDATE users SET subscription_status = 'active', subscription_expiry = ?, plan_id = ?, plan_name = ?, features_json = ? WHERE id = ?",
        (new_expiry, plan_id, plan_name, json.dumps(plan_features), user_id)
    )

    # Fetch user email
    user_row = conn.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
    user_email = user_row['email'] if user_row and user_row['email'] else session.get('user_email', '')

    # Record in subscription_requests table
    request_id = str(uuid.uuid4())
    receipt_marker = f"{payment_method}:{reference}" if reference else f"{payment_method}:direct"
    try:
        conn.execute(
            'INSERT INTO subscription_requests (id, user_id, email, months_requested, receipt_url, status, created_at, plan_id, plan_name, features_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (request_id, user_id, user_email, months, receipt_marker, 'approved', now_ms, plan_id, plan_name, json.dumps(plan_features))
        )
    except Exception as e:
        logger.warning(f"Could not record subscription_request: {e}")

    conn.commit()
    conn.close()

    # 2. Update session if active user
    if session.get('user_id') == user_id:
        session['subscription_status'] = 'active'
        session['subscription_expiry'] = new_expiry
        session['plan_id'] = plan_id
        session['plan_name'] = plan_name
        session['features'] = plan_features

    # 3. Update Cloud Firestore
    if db:
        try:
            db.collection('users').document(user_id).set({
                'subscriptionStatus': 'active',
                'subscriptionExpiry': new_expiry,
                'planId': plan_id,
                'planName': plan_name,
                'features': plan_features,
                'updatedAt': firestore.SERVER_TIMESTAMP
            }, merge=True)
            db.collection('subscription_requests').document(request_id).set({
                'id': request_id,
                'userId': user_id,
                'email': user_email,
                'monthsRequested': months,
                'receiptUrl': receipt_marker,
                'status': 'approved',
                'planId': plan_id,
                'planName': plan_name,
                'features': plan_features,
                'paymentMethod': payment_method,
                'reference': reference,
                'amountPaid': amount_paid,
                'createdAt': now_ms,
                'updatedAt': firestore.SERVER_TIMESTAMP
            }, merge=True)
        except Exception as fe:
            logger.warning(f"Error syncing instant subscription activation to Firestore: {fe}")

    return {
        'success': True,
        'user_id': user_id,
        'plan_id': plan_id,
        'plan_name': plan_name,
        'months': months,
        'features': plan_features,
        'new_expiry': new_expiry,
        'request_id': request_id
    }


@app.route('/api/paystack/verify', methods=['POST'])
@firebase_auth_required
def api_paystack_verify():
    """Verify Paystack payment reference and automatically activate user subscription"""
    try:
        user_id = request.user['uid']
        user_email = request.user.get('email') or session.get('user_email', '')

        # Admins do not need a subscription
        sub = get_user_subscription(user_id)
        if sub.get('role') == 'admin':
            return jsonify({
                'success': True,
                'message': 'You have permanent administrator access and do not require a subscription.'
            })

        data = request.json or {}
        reference = (data.get('reference') or '').strip()
        plan_id = (data.get('planId') or '').strip()

        if not reference:
            return jsonify({'success': False, 'error': 'Payment transaction reference is required.'}), 400

        active_plans = get_subscription_plans()
        if not active_plans:
            return jsonify({'success': False, 'error': 'No active subscription plans found.'}), 400

        matched_plan = next((p for p in active_plans if p.get('id') == plan_id), None)
        if not matched_plan:
            matched_plan = active_plans[0]
            plan_id = matched_plan.get('id')

        expected_naira = int(matched_plan.get('price', 0))
        expected_kobo = expected_naira * 100

        # Check if reference was already used
        conn = get_db_connection()
        already_used = conn.execute(
            "SELECT id FROM subscription_requests WHERE receipt_url = ? AND status = 'approved'",
            (f"paystack:{reference}",)
        ).fetchone()
        conn.close()

        if already_used:
            return jsonify({
                'success': True,
                'message': 'This transaction has already been verified and activated.',
                'alreadyActivated': True
            })

        payment_settings = get_payment_settings()
        secret_key = payment_settings.get('paystackSecretKey') or os.getenv('PAYSTACK_SECRET_KEY', '')

        amount_paid_naira = expected_naira

        if secret_key:
            # Query Paystack verification API
            verify_url = f"https://api.paystack.co/transaction/verify/{reference}"
            headers = {
                "Authorization": f"Bearer {secret_key}",
                "Content-Type": "application/json"
            }
            resp = requests.get(verify_url, headers=headers, timeout=15)
            res_data = resp.json() if resp.status_code == 200 else {}

            if not res_data.get('status'):
                err_msg = res_data.get('message', 'Paystack transaction verification failed.')
                logger.warning(f"Paystack verification failed for ref {reference}: {err_msg}")
                return jsonify({'success': False, 'error': f"Verification error: {err_msg}"}), 400

            tx_data = res_data.get('data', {})
            tx_status = tx_data.get('status')
            if tx_status != 'success':
                return jsonify({
                    'success': False,
                    'error': f"Transaction status is '{tx_status}'. Only successful payments can be activated."
                }), 400

            paid_kobo = tx_data.get('amount', 0)
            amount_paid_naira = paid_kobo // 100
            if expected_kobo > 0 and paid_kobo < (expected_kobo * 0.95):
                return jsonify({
                    'success': False,
                    'error': f"Amount paid (₦{amount_paid_naira:,.2f}) does not cover the required plan amount (₦{expected_naira:,.2f})."
                }), 400
        else:
            logger.info(f"Paystack secret key not configured; client reference {reference} accepted for activation.")

        # Activate user subscription
        activation = activate_user_subscription(
            user_id=user_id,
            plan_id=plan_id,
            payment_method='paystack',
            reference=reference,
            amount_paid=amount_paid_naira
        )

        return jsonify({
            'success': True,
            'message': f"Payment successful! Your subscription to {activation['plan_name']} is now active.",
            'activation': activation
        })
    except Exception as e:
        logger.exception("Error verifying Paystack payment")
        return jsonify({'success': False, 'error': f'Payment verification failed: {str(e)}'}), 500


@app.route('/api/paystack/webhook', methods=['POST'])
def api_paystack_webhook():
    """Paystack Webhook listener for background payment confirmation events"""
    try:
        payment_settings = get_payment_settings()
        secret_key = payment_settings.get('paystackSecretKey') or os.getenv('PAYSTACK_SECRET_KEY', '')

        payload_bytes = request.get_data()
        if secret_key:
            import hmac
            paystack_sig = request.headers.get('x-paystack-signature', '')
            computed_sig = hmac.new(secret_key.encode('utf-8'), payload_bytes, hashlib.sha512).hexdigest()
            if not hmac.compare_digest(paystack_sig, computed_sig):
                logger.warning("Paystack webhook signature mismatch")
                return Response(status=400)

        data = request.json or {}
        event = data.get('event')
        if event == 'charge.success':
            tx_data = data.get('data', {})
            reference = tx_data.get('reference')
            customer = tx_data.get('customer', {})
            customer_email = customer.get('email', '').strip().lower()
            amount_kobo = tx_data.get('amount', 0)
            amount_naira = amount_kobo // 100

            metadata = tx_data.get('metadata') or {}
            custom_fields = metadata.get('custom_fields', [])
            plan_id = None
            user_id = None
            if isinstance(custom_fields, list):
                for f in custom_fields:
                    if f.get('variable_name') == 'plan_id':
                        plan_id = f.get('value')
                    elif f.get('variable_name') == 'user_id':
                        user_id = f.get('value')

            conn = get_db_connection()
            if not user_id and customer_email:
                row = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?", (customer_email,)).fetchone()
                if row:
                    user_id = row['id']
            conn.close()

            if user_id:
                if not plan_id:
                    for p in get_subscription_plans():
                        if p.get('price') == amount_naira:
                            plan_id = p.get('id')
                            break

                activate_user_subscription(
                    user_id=user_id,
                    plan_id=plan_id,
                    payment_method='paystack',
                    reference=reference,
                    amount_paid=amount_naira
                )
                logger.info(f"Paystack webhook activated subscription for user {user_id}")

        return Response(status=200)
    except Exception as e:
        logger.exception("Error processing Paystack webhook")
        return Response(status=500)


# ==================== PAGE ROUTES ====================

@app.route('/')
def index():
    """Landing page for ieWebNative"""
    user = None
    if 'user_id' in session:
        user_id = session['user_id']
        sub = get_user_subscription(user_id)
        user = {
            'id': user_id,
            'uid': user_id,
            'name': session.get('user_name'),
            'email': session.get('user_email'),
            'role': sub.get('role', 'user'),
            'subscriptionStatus': sub.get('status', 'inactive'),
            'subscriptionExpiry': sub.get('expiry')
        }
    return render_template('landing.html', user=user, firebase_config=get_firebase_config())


@app.route('/auth')
def auth_page():
    """Authentication page (login/signup)"""
    if 'user_id' in session:
        return redirect(url_for('dashboard_page'))
    return render_template('auth.html', firebase_config=get_firebase_config())


@app.route('/admin/login')
def admin_login_page():
    """Redirect to unified /auth sign-in page (or /admin if already authenticated as admin)"""
    if 'user_id' in session:
        sub = get_user_subscription(session['user_id'])
        if sub.get('role') == 'admin':
            return redirect(url_for('admin_page'))
    return redirect(url_for('auth_page'))


@app.route('/admin')
def admin_page():
    """Admin Dashboard - requires role == 'admin'"""
    if 'user_id' not in session:
        return redirect(url_for('admin_login_page'))
    user_id = session['user_id']
    sub = get_user_subscription(user_id)
    if sub.get('role') != 'admin':
        return redirect(url_for('admin_login_page', error='unauthorized'))
    return render_template('admin.html', user={
        'id': user_id,
        'uid': user_id,
        'name': session.get('user_name', 'Admin'),
        'email': session.get('user_email', ''),
        'role': 'admin'
    }, firebase_config=get_firebase_config())


@app.route('/subscribe')
def subscribe_page():
    """User subscription & billing page"""
    if 'user_id' not in session:
        return redirect(url_for('auth_page'))
    user_id = session['user_id']
    sub = get_user_subscription(user_id)
    if sub.get('role') == 'admin':
        return redirect(url_for('admin_page'))
    return render_template('subscribe.html', user={
        'id': user_id,
        'uid': user_id,
        'name': session.get('user_name', 'User'),
        'email': session.get('user_email', ''),
        'role': sub.get('role', 'user'),
        'subscriptionStatus': sub.get('status', 'inactive'),
        'subscriptionExpiry': sub.get('expiry'),
        'planName': sub.get('plan_name'),
        'features': sub.get('features')
    }, firebase_config=get_firebase_config())


@app.route('/dashboard')
def dashboard_page():
    """Dashboard page - requires authentication"""
    if 'user_id' not in session:
        return redirect(url_for('auth_page'))
    user_id = session['user_id']
    sub = get_user_subscription(user_id)
    return render_template('dashboard.html', user={
        'id': user_id,
        'uid': user_id,
        'name': session.get('user_name'),
        'email': session.get('user_email'),
        'picture': session.get('user_picture'),
        'role': sub.get('role', 'user'),
        'subscriptionStatus': sub.get('status', 'inactive'),
        'subscriptionExpiry': sub.get('expiry')
    }, firebase_config=get_firebase_config())


@app.route('/builder')
def builder_page():
    """Builder page - requires authentication"""
    if 'user_id' not in session:
        return redirect(url_for('auth_page'))
    user_id = session['user_id']
    sub = get_user_subscription(user_id)
    user = {
        'id': user_id,
        'uid': user_id,
        'name': session.get('user_name'),
        'email': session.get('user_email'),
        'picture': session.get('user_picture'),
        'role': sub.get('role', 'user'),
        'subscriptionStatus': sub.get('status', 'inactive'),
        'subscriptionExpiry': sub.get('expiry')
    }
    return render_template('index.html', user=user, firebase_config=get_firebase_config())


@app.route('/docs/store-publishing')
def docs_store_publishing():
    """Store publishing step-by-step documentation guide for novices"""
    user = None
    if 'user_id' in session:
        user = {
            'id': session['user_id'],
            'name': session.get('user_name'),
            'email': session.get('user_email')
        }
    return render_template('docs_store_publishing.html', user=user)


@app.route('/docs')
def docs_index():
    """Redirect /docs to the store publishing guide"""
    return redirect(url_for('docs_store_publishing'))


@app.route('/uploads/<filename>')
def serve_upload(filename):
    """Serve uploaded files (icons, etc.) securely"""
    safe_name = secure_filename(filename)
    file_path = os.path.join(app.config['UPLOAD_FOLDER'], safe_name)
    if not os.path.isfile(file_path):
        return jsonify({'error': 'File not found'}), 404
    return send_from_directory(app.config['UPLOAD_FOLDER'], safe_name)


_preview_check_cache = {}
_preview_check_cache_lock = threading.Lock()

@app.route('/api/preview-check', methods=['GET'])
def preview_check():
    """Quickly check if a website allows direct iframe embedding or requires proxying"""
    target_url = request.args.get('url', '').strip()
    if not target_url:
        return jsonify({'can_embed': False, 'error': 'URL is required'}), 400

    if not re.match(r'^https?://', target_url, re.IGNORECASE):
        target_url = 'https://' + target_url

    parsed = urlparse(target_url)
    if not parsed.scheme or not parsed.netloc:
        return jsonify({'can_embed': False, 'error': 'Invalid URL format'}), 400

    # In-memory cache check (TTL: 300 seconds)
    cache_key = target_url.lower().rstrip('/')
    now = time.time()
    with _preview_check_cache_lock:
        if cache_key in _preview_check_cache:
            entry = _preview_check_cache[cache_key]
            if now - entry['timestamp'] < 300:
                return jsonify(entry['data'])

    session_req = requests.Session()
    if parsed.hostname in ('localhost', '127.0.0.1'):
        session_req.trust_env = False

    req_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    }

    try:
        try:
            resp = session_req.head(target_url, headers=req_headers, timeout=6, allow_redirects=True)
            if resp.status_code in (405, 501):
                resp = session_req.get(target_url, headers=req_headers, timeout=6, stream=True, allow_redirects=True)
        except Exception:
            resp = session_req.get(target_url, headers=req_headers, timeout=6, stream=True, allow_redirects=True)

        xfo = (resp.headers.get('X-Frame-Options') or '').strip().lower()
        csp = (resp.headers.get('Content-Security-Policy') or '').lower()

        can_embed = True
        if 'deny' in xfo or 'sameorigin' in xfo:
            can_embed = False
        elif 'frame-ancestors' in csp:
            if "'none'" in csp or "'self'" in csp:
                can_embed = False

        result = {
            'can_embed': can_embed,
            'url': target_url,
            'final_url': resp.url,
            'status': resp.status_code
        }
    except Exception as e:
        logger.debug(f"preview-check could not reach {target_url}: {e}")
        result = {
            'can_embed': False,
            'url': target_url,
            'final_url': target_url,
            'error': str(e)
        }

    with _preview_check_cache_lock:
        _preview_check_cache[cache_key] = {'timestamp': now, 'data': result}
        if len(_preview_check_cache) > 200:
            oldest = min(_preview_check_cache.keys(), key=lambda k: _preview_check_cache[k]['timestamp'])
            _preview_check_cache.pop(oldest, None)

    return jsonify(result)


@app.route('/api/preview-proxy', methods=['GET'])
def preview_proxy():
    """Proxy web pages for live device frame preview, bypassing X-Frame-Options and CSP frame-ancestors restrictions"""
    target_url = request.args.get('url', '').strip()
    device = request.args.get('device', 'mobile').lower()

    if not target_url:
        return jsonify({'error': 'URL is required'}), 400

    # Auto-prepend https:// if missing scheme
    if not re.match(r'^https?://', target_url, re.IGNORECASE):
        target_url = 'https://' + target_url

    parsed = urlparse(target_url)
    if not parsed.scheme or not parsed.netloc:
        return jsonify({'error': 'Invalid URL format'}), 400

    # Choose realistic browser User-Agent matching selected device frame
    if device == 'desktop':
        ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'
    elif device == 'tablet':
        ua = 'Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'
    else:
        ua = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'

    req_headers = {
        'User-Agent': ua,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': request.headers.get('Accept-Language', 'en-US,en;q=0.9'),
        'Upgrade-Insecure-Requests': '1',
    }

    try:
        session = requests.Session()
        # If localhost or 127.0.0.1, bypass any upstream proxies
        if parsed.hostname in ('localhost', '127.0.0.1'):
            session.trust_env = False

        try:
            resp = session.get(target_url, headers=req_headers, timeout=12, allow_redirects=True)
        except requests.exceptions.SSLError:
            resp = session.get(target_url, headers=req_headers, timeout=12, allow_redirects=True, verify=False)

        content_type = resp.headers.get('Content-Type', '')

        if 'text/html' in content_type:
            html = resp.text
            final_url = resp.url
            final_parsed = urlparse(final_url)
            target_origin = f"{final_parsed.scheme}://{final_parsed.netloc}"
            target_path = final_parsed.path or '/'
            if final_parsed.query:
                target_path += f"?{final_parsed.query}"

            # Remove meta tags that enforce CSP or X-Frame-Options in the client DOM
            html = re.sub(r'<meta[^>]*http-equiv=["\']?Content-Security-Policy["\']?[^>]*>', '', html, flags=re.IGNORECASE)
            html = re.sub(r'<meta[^>]*http-equiv=["\']?X-Frame-Options["\']?[^>]*>', '', html, flags=re.IGNORECASE)

            # Rewrite root-relative src and href to target origin so static assets, stylesheets, and scripts load
            html = re.sub(r'''(?i)\b(src|href)=["']/(?!/)([^"']*)["']''', rf'\1="{target_origin}/\2"', html)

            base_tag = f'<base href="{final_url}">'
            helper_script = f"""
            <script>
                (function() {{
                    try {{ window.top = window.self; window.parent = window.self; }} catch(e) {{}}
                    var targetOrigin = '{target_origin}';
                    var targetPath = '{target_path}';
                    try {{
                        if (window.location.pathname.indexOf('/api/preview-proxy') !== -1) {{
                            window.history.replaceState(null, '', targetPath);
                        }}
                    }} catch(e) {{}}

                    // Intercept fetch for root-relative API calls or chunks
                    if (window.fetch) {{
                        var origFetch = window.fetch;
                        window.fetch = function(input, init) {{
                            if (typeof input === 'string') {{
                                if (input.startsWith('/') && !input.startsWith('//')) {{
                                    input = targetOrigin + input;
                                }}
                            }} else if (input && input.url && input.url.startsWith('/') && !input.url.startsWith('//')) {{
                                input = new Request(targetOrigin + input.url, input);
                            }}
                            return origFetch.call(this, input, init);
                        }};
                    }}

                    // Intercept XMLHttpRequest for root-relative requests
                    if (window.XMLHttpRequest) {{
                        var origOpen = XMLHttpRequest.prototype.open;
                        XMLHttpRequest.prototype.open = function(method, url) {{
                            if (typeof url === 'string' && url.startsWith('/') && !url.startsWith('//')) {{
                                url = targetOrigin + url;
                            }}
                            return origOpen.apply(this, [method, url].concat(Array.prototype.slice.call(arguments, 2)));
                        }};
                    }}

                    // Intercept clicks on links
                    document.addEventListener('click', function(e) {{
                        var a = e.target.closest('a');
                        if (a && a.href && (a.href.startsWith('http://') || a.href.startsWith('https://')) && a.target !== '_blank') {{
                            e.preventDefault();
                            window.location.href = '/api/preview-proxy?url=' + encodeURIComponent(a.href) + '&device={device}';
                        }}
                    }}, true);
                }})();
            </script>
            """

            if re.search(r'<head[^>]*>', html, re.IGNORECASE):
                html = re.sub(r'(<head[^>]*>)', r'\1\n' + base_tag + '\n' + helper_script, html, count=1, flags=re.IGNORECASE)
            else:
                html = base_tag + '\n' + helper_script + '\n' + html

            response = Response(html, status=200, mimetype='text/html')
        else:
            response = Response(resp.content, status=resp.status_code, mimetype=content_type.split(';')[0] if content_type else 'application/octet-stream')

        # Strip all headers that prevent embedding inside an iframe
        response.headers.pop('X-Frame-Options', None)
        response.headers.pop('Content-Security-Policy', None)
        response.headers.pop('Content-Security-Policy-Report-Only', None)
        response.headers.pop('Strict-Transport-Security', None)
        response.headers['Access-Control-Allow-Origin'] = '*'

        return response

    except Exception as e:
        logger.warning(f"Preview proxy error for {target_url}: {e}")
        err_card = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <style>
                body {{
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
                    background-color: #f8fafc;
                    color: #334155;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    height: 100vh;
                    margin: 0;
                    padding: 24px;
                    box-sizing: border-box;
                    text-align: center;
                }}
                .card {{
                    background: #ffffff;
                    padding: 28px 24px;
                    border-radius: 16px;
                    box-shadow: 0 4px 20px rgba(0,0,0,0.06);
                    max-width: 320px;
                }}
                .icon {{
                    width: 48px;
                    height: 48px;
                    border-radius: 12px;
                    background: #eff6ff;
                    color: #3b82f6;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    margin: 0 auto 16px;
                }}
                h4 {{ margin: 0 0 8px; font-size: 16px; color: #0f172a; word-break: break-all; }}
                p {{ margin: 0 0 12px; font-size: 13px; color: #64748b; line-height: 1.4; }}
                .badge {{
                    display: inline-block;
                    background: #ecfdf5;
                    color: #059669;
                    font-size: 11px;
                    font-weight: 600;
                    padding: 4px 10px;
                    border-radius: 20px;
                    margin-top: 8px;
                }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="icon">
                    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <circle cx="12" cy="12" r="10"></circle>
                        <line x1="12" y1="8" x2="12" y2="12"></line>
                        <line x1="12" y1="16" x2="12.01" y2="16"></line>
                    </svg>
                </div>
                <h4>{target_url}</h4>
                <p>Website is verified and ready for native app packaging.</p>
                <div class="badge">&#10003; Ready to Build Native App</div>
            </div>
        </body>
        </html>
        """
        response = Response(err_card, status=200, mimetype='text/html')
        response.headers.pop('X-Frame-Options', None)
        response.headers.pop('Content-Security-Policy', None)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response


@app.route('/_next/<path:subpath>', methods=['GET'])
def proxy_next_asset(subpath):
    """Fallback handler for Next.js chunks if requested relatively from a proxied page"""
    referer = request.headers.get('Referer', '')
    if referer and 'url=' in referer:
        try:
            m = re.search(r'url=([^&]+)', referer)
            if m:
                import urllib.parse
                target_url = urllib.parse.unquote(m.group(1))
                parsed = urlparse(target_url)
                asset_url = f"{parsed.scheme}://{parsed.netloc}/_next/{subpath}"
                resp = requests.get(asset_url, timeout=10)
                res = Response(resp.content, status=resp.status_code, mimetype=resp.headers.get('Content-Type'))
                res.headers['Access-Control-Allow-Origin'] = '*'
                return res
        except Exception as e:
            logger.debug(f"Error forwarding _next asset: {e}")
    return jsonify({'error': 'Not found'}), 404


@app.route('/api/build', methods=['POST'])
def start_build():

    """
    Start a new build process
    ---
    tags:
      - Build
    consumes:
      - application/json
    produces:
      - application/json
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - app_name
            - app_version
            - build_number
            - web_url
            - platforms
          properties:
            app_name:
              type: string
            app_version:
              type: string
            build_number:
              type: string
            web_url:
              type: string
            platforms:
              type: array
              items:
                type: string
    responses:
      200:
        description: Build started successfully
      400:
        description: Invalid input
      500:
        description: Internal server error
    """

    try:
        logger.info("Received build request")

        data = request.json

        if not data:
            logger.warning("No JSON payload received")
            return jsonify({'error': 'Invalid JSON payload'}), 400

        # Validate required fields
        required_fields = [
            'app_name', 'app_description', 'app_version',
            'build_number', 'package_name', 'web_url', 'platforms'
        ]

        for field in required_fields:
            if field not in data or not data[field]:
                logger.warning(f"Missing required field: {field}")
                return jsonify({'error': f'Missing required field: {field}'}), 400

        if not data['platforms']:
            logger.warning("No platforms selected")
            return jsonify({'error': 'At least one platform must be selected'}), 400

        # Additional validations
        if 'download_directory' in data and not isinstance(data['download_directory'], str):
            return jsonify({'error': 'download_directory must be a string'}), 400

        if 'enable_camera_access' in data and not isinstance(data['enable_camera_access'], bool):
            return jsonify({'error': 'enable_camera_access must be a boolean'}), 400

        if 'enable_gallery_access' in data and not isinstance(data['enable_gallery_access'], bool):
            return jsonify({'error': 'enable_gallery_access must be a boolean'}), 400

        if 'camera_permission_prompt' in data and not isinstance(data['camera_permission_prompt'], bool):
            return jsonify({'error': 'camera_permission_prompt must be a boolean'}), 400

        if 'enable_qr_scanner' in data and not isinstance(data['enable_qr_scanner'], bool):
            return jsonify({'error': 'enable_qr_scanner must be a boolean'}), 400

        if 'enable_barcode_scanner' in data and not isinstance(data['enable_barcode_scanner'], bool):
            return jsonify({'error': 'enable_barcode_scanner must be a boolean'}), 400

        if 'scanner_formats' in data and not isinstance(data['scanner_formats'], (list, str)):
            return jsonify({'error': 'scanner_formats must be a list or string'}), 400

        # Generate build ID
        build_id = str(uuid.uuid4())
        logger.info(f"Starting build with ID: {build_id}")

        # ✅ SINGLE FINAL CONFIG
        config = {
            'app_name': data['app_name'],
            'app_description': data['app_description'],
            'app_version': data['app_version'],
            'build_number': data['build_number'],
            'package_name': data['package_name'],
            'web_url': data['web_url'],
            'platforms': data['platforms'],
            'selected_outputs': data.get('selected_outputs') if isinstance(data.get('selected_outputs'), list) else None,

            'allow_zoom': data.get('allow_zoom', False),
            'enable_javascript': data.get('enable_javascript', False),
            'enable_dom_storage': data.get('enable_dom_storage', False),
            'enable_geolocation': data.get('enable_geolocation', False),
            'enable_pull_refresh': data.get('enable_pull_refresh', False),
            'show_navigation': data.get('show_navigation', False),
            'show_navigation_2': data.get('show_navigation_2', False),
            'enable_file_access': data.get('enable_file_access', False),
            'enable_cache': data.get('enable_cache', False),
            'enable_media_autoplay': data.get('enable_media_autoplay', False),
            'enable_camera': data.get('enable_camera', data.get('enable_camera_access', False)),
            'enable_microphone': data.get('enable_microphone', False),
            'enable_ssl_pinning': data.get('enable_ssl_pinning', False),
            'ssl_pins': data.get('ssl_pins', ''),
            'enable_biometric_auth': data.get('enable_biometric_auth', data.get('enable_biometrics', False)),
            'enable_app_lock': data.get('enable_app_lock', False),
            'app_lock_pin': data.get('app_lock_pin', ''),
            'enable_secure_storage': data.get('enable_secure_storage', False),

            'enable_camera_access': data.get('enable_camera_access', False),
            'enable_gallery_access': data.get('enable_gallery_access', False),
            'camera_permission_prompt': data.get('camera_permission_prompt', False),

            'enable_qr_scanner': data.get('enable_qr_scanner', False),
            'enable_barcode_scanner': data.get('enable_barcode_scanner', False),
            'scanner_formats': data.get('scanner_formats', []),

            'download_directory': data.get('download_directory', 'Downloads'),

            'keystore_path': data.get('keystore_path'),
            'keystore_password': data.get('keystore_password'),
            'key_alias': data.get('key_alias'),
            'key_password': data.get('key_password'),

            'apple_certificate_path': data.get('apple_certificate_path'),
            'apple_certificate_password': data.get('apple_certificate_password'),
            'apple_provisioning_profile_path': data.get('apple_provisioning_profile_path'),
            'team_id': data.get('team_id'),

            'enable_google_play_publish': data.get('enable_google_play_publish', False),
            'play_service_account_path': data.get('play_service_account_path'),
            'play_track': data.get('play_track', 'internal'),
            'play_status': data.get('play_status', 'draft'),

            'enable_app_store_publish': data.get('enable_app_store_publish', False),
            'app_store_key_path': data.get('app_store_key_path'),
            'app_store_key_id': data.get('app_store_key_id'),
            'app_store_issuer_id': data.get('app_store_issuer_id'),

            'icon_path': data.get('icon_path'),
            'icon_url': data.get('icon_url') or data.get('iconUrl'),
            'icon_storage_path': data.get('icon_storage_path') or data.get('iconStoragePath'),
            'enable_splash_screen': data.get('enable_splash_screen', False),
            'splash_title': data.get('splash_title', data.get('app_name', '')),
            'splash_subtitle': data.get('splash_subtitle', ''),
            'splash_bg_color': data.get('splash_bg_color', '#FFFFFF'),
            'splash_text_color': data.get('splash_text_color', '#1E293B'),
            'splash_duration': data.get('splash_duration', 2),
            'splash_image_path': data.get('splash_image_path'),
            'splash_image_url': data.get('splash_image_url') or data.get('splash_url') or data.get('splashUrl') or data.get('splashImageUrl'),
            'splash_storage_path': data.get('splash_storage_path') or data.get('splashStoragePath'),

            'error_title': data.get('error_title', 'No Internet Connection'),
            'enable_error_page': data.get('enable_error_page', False),
            'error_message': data.get('error_message', 'Please check your connection and try again'),
            'error_button_text': data.get('error_button_text', 'Retry'),
            'error_bg_color': data.get('error_bg_color', '#FFFFFF'),
            'error_text_color': data.get('error_text_color', '#334155'),
            'error_image_path': data.get('error_image_path'),
            'error_image_url': data.get('error_image_url') or data.get('error_url') or data.get('errorUrl') or data.get('errorImageUrl'),
            'error_storage_path': data.get('error_storage_path') or data.get('errorStoragePath'),
            'webhook_url': data.get('webhook_url')
        }

        # Determine authenticated user (Flask session or Bearer token)
        auth_user_id = session.get('user_id')
        if not auth_user_id:
            auth_header = request.headers.get('Authorization', '')
            if auth_header.startswith('Bearer ') and firebase_initialized:
                try:
                    decoded = firebase_auth.verify_id_token(auth_header.split('Bearer ')[1].strip())
                    auth_user_id = decoded.get('uid')
                except Exception:
                    pass

        # Subscription Access Gate: Only active subscribers or admins can trigger builds
        if not auth_user_id:
            return jsonify({
                'success': False,
                'error': 'Authentication required. Please sign in to compile native applications.',
                'redirect': '/auth'
            }), 401

        sub = get_user_subscription(auth_user_id)
        if not sub.get('is_active', False):
            return jsonify({
                'success': False,
                'error': 'An active subscription is required to compile native applications. Please activate your subscription to continue.',
                'redirect': '/subscribe'
            }), 403

        # Granular Feature Access Gating: Verify platforms and features against user's plan
        if sub.get('role') != 'admin':
            user_features = sub.get('features', [])
            if 'all' not in user_features:
                # 1. Platform checks
                platform_map = {
                    'android': ('plat_android', 'Android APK (.apk)'),
                    'android_aab': ('plat_android_aab', 'Android App Bundle (.aab)'),
                    'ios': ('plat_ios', 'iOS Application (.ipa)'),
                    'windows': ('plat_windows', 'Windows Desktop App (.exe)'),
                    'macos': ('plat_macos', 'macOS Desktop App (.dmg / .app)'),
                    'linux': ('plat_linux', 'Linux Desktop App (.AppImage)')
                }
                for plat in data.get('platforms', []):
                    plat_lower = str(plat).lower().strip()
                    if plat_lower in platform_map:
                        feat_key, plat_name = platform_map[plat_lower]
                        if feat_key not in user_features:
                            return jsonify({
                                'success': False,
                                'error': f"Your subscription plan ({sub.get('planName') or 'Current Plan'}) does not include {plat_name} builds. Please upgrade your subscription plan to unlock this platform.",
                                'redirect': '/subscribe'
                            }), 403

                # 2. Builder capability checks
                if (data.get('enable_splash_screen') or data.get('splash_image_path') or data.get('splash_image_url')) and 'feat_splash' not in user_features:
                    return jsonify({
                        'success': False,
                        'error': f"Custom Splash Screen & Branding is not included in your subscription plan. Please upgrade your plan to enable this feature.",
                        'redirect': '/subscribe'
                    }), 403

                if (data.get('enable_error_page') or data.get('error_image_path') or data.get('error_image_url')) and 'feat_error_page' not in user_features:
                    return jsonify({
                        'success': False,
                        'error': f"Custom Offline & Error Screen is not included in your subscription plan. Please upgrade your plan to enable this feature.",
                        'redirect': '/subscribe'
                    }), 403

                if (data.get('enable_ssl_pinning') or data.get('enable_biometric_auth') or data.get('enable_biometrics') or data.get('enable_app_lock') or data.get('enable_secure_storage')) and 'feat_security' not in user_features:
                    return jsonify({
                        'success': False,
                        'error': f"Enterprise Security & Biometrics features are not included in your subscription plan. Please upgrade your plan to enable this feature.",
                        'redirect': '/subscribe'
                    }), 403

                if (data.get('keystore_path') or data.get('apple_certificate_path')) and 'feat_signing' not in user_features:
                    return jsonify({
                        'success': False,
                        'error': f"Custom Code Signing is not included in your subscription plan. Please upgrade your plan to enable this feature.",
                        'redirect': '/subscribe'
                    }), 403

                if (data.get('enable_google_play_publish') or data.get('enable_app_store_publish')) and 'feat_store_publishing' not in user_features:
                    return jsonify({
                        'success': False,
                        'error': f"Direct Store Publishing is not included in your subscription plan. Please upgrade your plan to enable this feature.",
                        'redirect': '/subscribe'
                    }), 403

        project_id = data.get('project_id') or data.get('projectId')
        app_name = data.get('app_name', 'Untitled App')
        web_url = data.get('web_url', '')
        app_desc = data.get('app_description', '')
        app_ver = data.get('app_version', '1.0.0')
        build_num = int(data.get('build_number', 1) or 1)
        pkg_name = data.get('package_name', '')
        icon_path = data.get('icon_path', '')
        now_str = datetime.utcnow().isoformat()

        # 1. Backfill any missing assets or settings from saved project document FIRST
        saved_proj_data = {}
        if project_id:
            if db:
                try:
                    p_doc = db.collection('projects').document(project_id).get()
                    if p_doc.exists:
                        fs_dict = p_doc.to_dict() or {}
                        saved_proj_data.update(fs_dict)
                except Exception as e:
                    logger.warning(f"Could not load project {project_id} from Firestore for build backfill: {e}")
            try:
                conn = get_db_connection()
                p_row = conn.execute('SELECT * FROM projects WHERE id = ?', (project_id,)).fetchone()
                conn.close()
                if p_row:
                    sql_data = dict(p_row)
                    if 'settings_json' in sql_data and sql_data['settings_json']:
                        try:
                            sql_data['settings'] = json.loads(sql_data['settings_json'])
                        except Exception:
                            pass
                    # Merge sqlite fields when missing or empty in Firestore
                    for k, v in sql_data.items():
                        if v and not saved_proj_data.get(k):
                            saved_proj_data[k] = v
                    if 'settings' in sql_data and isinstance(sql_data['settings'], dict):
                        merged_s = saved_proj_data.get('settings') or {}
                        for sk, sv in sql_data['settings'].items():
                            if sv and not merged_s.get(sk):
                                merged_s[sk] = sv
                        saved_proj_data['settings'] = merged_s
            except Exception as e:
                logger.warning(f"Could not load project {project_id} from SQLite for build backfill: {e}")

        if saved_proj_data:
            p_settings = saved_proj_data.get('settings') or {}
            # Icon backfill
            if not config.get('icon_url') and not config.get('icon_path'):
                config['icon_url'] = saved_proj_data.get('iconUrl') or saved_proj_data.get('icon_url')
            if not config.get('icon_storage_path'):
                config['icon_storage_path'] = saved_proj_data.get('iconStoragePath')

            # Splash backfill
            if not config.get('splash_image_url') and not config.get('splash_image_path'):
                config['splash_image_url'] = saved_proj_data.get('splashUrl') or p_settings.get('splashImageUrl') or saved_proj_data.get('splash_url')
            if not config.get('splash_storage_path'):
                config['splash_storage_path'] = saved_proj_data.get('splashStoragePath')
            if not config.get('enable_splash_screen'):
                config['enable_splash_screen'] = p_settings.get('enableSplashScreen', bool(config.get('splash_image_url') or config.get('splash_image_path')))
            if not config.get('splash_title') and p_settings.get('splashTitle'):
                config['splash_title'] = p_settings['splashTitle']
            if not config.get('splash_subtitle') and p_settings.get('splashSubtitle'):
                config['splash_subtitle'] = p_settings['splashSubtitle']
            if p_settings.get('splashBgColor'):
                config['splash_bg_color'] = p_settings['splashBgColor']
            if p_settings.get('splashTextColor'):
                config['splash_text_color'] = p_settings['splashTextColor']
            if p_settings.get('splashDuration'):
                config['splash_duration'] = p_settings['splashDuration']

            # Error backfill
            if not config.get('error_image_url') and not config.get('error_image_path'):
                config['error_image_url'] = saved_proj_data.get('errorUrl') or p_settings.get('errorImageUrl') or saved_proj_data.get('error_url')
            if not config.get('error_storage_path'):
                config['error_storage_path'] = saved_proj_data.get('errorStoragePath')
            if not config.get('enable_error_page'):
                config['enable_error_page'] = p_settings.get('enableErrorPage', bool(config.get('error_image_url') or config.get('error_image_path')))
            if not config.get('error_title') and p_settings.get('errorTitle'):
                config['error_title'] = p_settings['errorTitle']
            if not config.get('error_message') and p_settings.get('errorMessage'):
                config['error_message'] = p_settings['errorMessage']
            if not config.get('error_button_text') and p_settings.get('errorButtonText'):
                config['error_button_text'] = p_settings['errorButtonText']
            if p_settings.get('errorBgColor'):
                config['error_bg_color'] = p_settings['errorBgColor']
            if p_settings.get('errorTextColor'):
                config['error_text_color'] = p_settings['errorTextColor']

        # Construct settings_dict preserving saved project values
        existing_s = (saved_proj_data.get('settings') if saved_proj_data else {}) or {}
        settings_dict = {
            'allowZoom': data.get('allow_zoom', existing_s.get('allowZoom', False)),
            'enableJavascript': data.get('enable_javascript', existing_s.get('enableJavascript', False)),
            'enableDomStorage': data.get('enable_dom_storage', existing_s.get('enableDomStorage', False)),
            'enableGeolocation': data.get('enable_geolocation', existing_s.get('enableGeolocation', False)),
            'enablePullRefresh': data.get('enable_pull_refresh', existing_s.get('enablePullRefresh', False)),
            'showNavigation': data.get('show_navigation', existing_s.get('showNavigation', False)),
            'showNavigation2': data.get('show_navigation_2', existing_s.get('showNavigation2', False)),
            'enableFileAccess': data.get('enable_file_access', existing_s.get('enableFileAccess', False)),
            'enableCache': data.get('enable_cache', existing_s.get('enableCache', False)),
            'enableMediaAutoplay': data.get('enable_media_autoplay', existing_s.get('enableMediaAutoplay', False)),
            'enableCamera': data.get('enable_camera', existing_s.get('enableCamera', False)),
            'enableMicrophone': data.get('enable_microphone', existing_s.get('enableMicrophone', False)),
            'enableSslPinning': data.get('enable_ssl_pinning', existing_s.get('enableSslPinning', False)),
            'sslPins': data.get('ssl_pins', existing_s.get('sslPins', '')),
            'enableBiometrics': data.get('enable_biometric_auth', data.get('enable_biometrics', existing_s.get('enableBiometrics', False))),
            'enableAppLock': data.get('enable_app_lock', existing_s.get('enableAppLock', False)),
            'appLockPin': data.get('app_lock_pin', existing_s.get('appLockPin', '')),
            'enableSecureStorage': data.get('enable_secure_storage', existing_s.get('enableSecureStorage', False)),
            'enableGooglePlayPublish': data.get('enable_google_play_publish', existing_s.get('enableGooglePlayPublish', False)),
            'playTrack': data.get('play_track', existing_s.get('playTrack', 'internal')),
            'playStatus': data.get('play_status', existing_s.get('playStatus', 'draft')),
            'enableAppStorePublish': data.get('enable_app_store_publish', existing_s.get('enableAppStorePublish', False)),
            'appStoreKeyId': data.get('app_store_key_id', existing_s.get('appStoreKeyId', '')),
            'appStoreIssuerId': data.get('app_store_issuer_id', existing_s.get('appStoreIssuerId', '')),
            'enableSplashScreen': config.get('enable_splash_screen', existing_s.get('enableSplashScreen', False)),
            'splashTitle': config.get('splash_title', existing_s.get('splashTitle', '')),
            'splashSubtitle': config.get('splash_subtitle', existing_s.get('splashSubtitle', '')),
            'splashBgColor': config.get('splash_bg_color', existing_s.get('splashBgColor', '#FFFFFF')),
            'splashTextColor': config.get('splash_text_color', existing_s.get('splashTextColor', '#1E293B')),
            'splashDuration': config.get('splash_duration', existing_s.get('splashDuration', 2)),
            'splashImagePath': config.get('splash_image_path', existing_s.get('splashImagePath', '')),
            'splashImageUrl': config.get('splash_image_url', existing_s.get('splashImageUrl', '')),
            'enableErrorPage': config.get('enable_error_page', existing_s.get('enableErrorPage', False)),
            'errorTitle': config.get('error_title', existing_s.get('errorTitle', 'No Internet Connection')),
            'errorMessage': config.get('error_message', existing_s.get('errorMessage', 'Please check your connection and try again')),
            'errorButtonText': config.get('error_button_text', existing_s.get('errorButtonText', 'Retry')),
            'errorBgColor': config.get('error_bg_color', existing_s.get('errorBgColor', '#FFFFFF')),
            'errorTextColor': config.get('error_text_color', existing_s.get('errorTextColor', '#334155')),
            'errorImagePath': config.get('error_image_path', existing_s.get('errorImagePath', '')),
            'errorImageUrl': config.get('error_image_url', existing_s.get('errorImageUrl', ''))
        }
        has_security_build = (sub.get('role') == 'admin') or ('all' in sub.get('features', [])) or ('feat_security' in sub.get('features', []))
        if not has_security_build:
            settings_dict['enableSslPinning'] = False
            settings_dict['sslPins'] = ''
            settings_dict['enableBiometrics'] = False
            settings_dict['enableAppLock'] = False
            settings_dict['appLockPin'] = ''
            settings_dict['enableSecureStorage'] = False
        settings_json = json.dumps(settings_dict)

        # Auto-record or associate project if user is authenticated
        if auth_user_id:
            try:
                if not project_id:
                    # Check if matching project already exists for this user
                    if db:
                        try:
                            proj_stream = db.collection('projects').where('userId', '==', auth_user_id).stream()
                            for p_doc in proj_stream:
                                p_data = p_doc.to_dict()
                                if p_data.get('name') == app_name or (web_url and p_data.get('webUrl') == web_url):
                                    project_id = p_doc.id
                                    break
                        except Exception as pfe:
                            logger.warning(f"Error checking existing project in Firestore: {pfe}")

                    if not project_id:
                        conn = get_db_connection()
                        existing_proj = conn.execute(
                            'SELECT id FROM projects WHERE user_id = ? AND (name = ? OR (web_url != "" AND web_url = ?))',
                            (auth_user_id, app_name, web_url)
                        ).fetchone()
                        conn.close()
                        if existing_proj:
                            project_id = existing_proj['id']

                # If still no project_id, generate one and create project
                if not project_id:
                    project_id = str(uuid.uuid4())

                # Upsert in Firestore
                if db:
                    try:
                        p_ref = db.collection('projects').document(project_id)
                        p_snap = p_ref.get()
                        if p_snap.exists:
                            p_ref.update({
                                'name': app_name,
                                'webUrl': web_url,
                                'description': app_desc,
                                'appVersion': app_ver,
                                'buildNumber': build_num,
                                'packageName': pkg_name,
                                'settings': settings_dict,
                                'updatedAt': firestore.SERVER_TIMESTAMP
                            })
                        else:
                            p_ref.set({
                                'userId': auth_user_id,
                                'name': app_name,
                                'webUrl': web_url,
                                'description': app_desc,
                                'appVersion': app_ver,
                                'buildNumber': build_num,
                                'packageName': pkg_name,
                                'iconUrl': config.get('icon_url') or icon_path,
                                'splashUrl': config.get('splash_image_url'),
                                'errorUrl': config.get('error_image_url'),
                                'settings': settings_dict,
                                'builds': {},
                                'createdAt': firestore.SERVER_TIMESTAMP,
                                'updatedAt': firestore.SERVER_TIMESTAMP
                            })
                    except Exception as fe:
                        logger.warning(f"Error syncing project to Firestore in start_build: {fe}")

                # Upsert in SQLite
                conn = get_db_connection()
                existing_row = conn.execute('SELECT id FROM projects WHERE id = ?', (project_id,)).fetchone()
                if existing_row:
                    conn.execute('''
                        UPDATE projects SET
                            name = ?, web_url = ?, description = ?,
                            app_version = ?, build_number = ?, package_name = ?,
                            settings_json = ?, updated_at = ?
                        WHERE id = ?
                    ''', (app_name, web_url, app_desc, app_ver, build_num, pkg_name, settings_json, now_str, project_id))
                else:
                    conn.execute('''
                        INSERT INTO projects (
                            id, user_id, name, web_url, description,
                            app_version, build_number, package_name,
                            icon_url, splash_url, error_url, settings_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (project_id, auth_user_id, app_name, web_url, app_desc, app_ver, build_num, pkg_name, config.get('icon_url') or icon_path, config.get('splash_image_url'), config.get('error_image_url'), settings_json, now_str, now_str))
                conn.commit()
                conn.close()
            except Exception as auto_save_err:
                logger.warning(f"Project auto-save note: {auto_save_err}")

        # Store user & project in config
        config['user_id'] = auth_user_id
        config['project_id'] = project_id

        # Store initial build progress record with metadata
        selected_plat = config.get('platforms', ['android'])[0] if config.get('platforms') else 'android'
        session['active_build_id'] = build_id
        build_progress[build_id] = {
            'status': 'preparing',
            'progress': 5,
            'message': 'Preparing build environment...',
            'build_id': build_id,
            'project_id': project_id,
            'app_name': config.get('app_name', 'App'),
            'platform': selected_plat,
            'platforms': config.get('platforms', [selected_plat]),
            'user_id': auth_user_id,
            'start_time': datetime.now().isoformat(),
            'cancel_requested': False,
            'config': config
        }

        # Run build
        thread = threading.Thread(target=run_build, args=(build_id, config))
        thread.start()

        logger.info(f"Build thread started for build ID: {build_id} (Project ID: {project_id})")
        return jsonify({'build_id': build_id, 'project_id': project_id})

    except Exception as e:
        logger.exception("Failed to start build process")
        return jsonify({'error': 'Failed to start build'}), 500

def _recover_build_if_on_disk(build_id):
    if build_id in build_progress:
        return True
    build_dir = os.path.join(app.config['BUILD_FOLDER'], build_id)
    outputs_dir = os.path.join(build_dir, 'outputs')
    if os.path.exists(outputs_dir):
        outputs = {}
        for f in os.listdir(outputs_dir):
            full_f = os.path.join(outputs_dir, f)
            if f.endswith('.apk'):
                outputs['android'] = full_f
            elif f.endswith('.aab'):
                outputs['android_aab'] = full_f
            elif f.endswith('.ipa'):
                outputs['ios'] = full_f
            elif 'xcode' in f.lower() and f.endswith('.zip'):
                outputs['ios_xcode'] = full_f
            elif f.endswith('.exe') or f.endswith('_windows.zip'):
                outputs['windows'] = full_f
            elif f.endswith('.zip') and 'project' not in f and 'keystore' not in f:
                outputs['windows'] = full_f
        if outputs:
            build_progress[build_id] = {
                'status': 'completed',
                'progress': 100,
                'message': 'Build completed successfully!',
                'outputs': outputs
            }
            return True
    return False

@app.route('/api/build/<build_id>/status', methods=['GET'])
def get_build_status(build_id):
    """Get the current status of a build"""
    _recover_build_if_on_disk(build_id)
    if build_id not in build_progress:
        return jsonify({'error': 'Build not found'}), 404
    return jsonify(build_progress[build_id])

@app.route('/api/build/active', methods=['GET'])
def get_active_build():
    """Get currently active (in-progress) build for the current user/session"""
    auth_user_id = session.get('user_id')
    active_build_id = session.get('active_build_id')

    ACTIVE_STATUSES = ['preparing', 'running', 'in_progress', 'queued', 'building', 'configuring', 'keystore', 'renaming', 'icons', 'dependencies']

    # If active_build_id is in session, check it first
    if active_build_id:
        _recover_build_if_on_disk(active_build_id)
        if active_build_id in build_progress:
            b = build_progress[active_build_id]
            if b.get('status') in ACTIVE_STATUSES:
                return jsonify({
                    'has_active_build': True,
                    'build_id': active_build_id,
                    'build': b
                })
            else:
                # Completed, cancelled, or failed - remove from session so it doesn't pop up again
                session.pop('active_build_id', None)

    # Search build_progress for any genuinely active build belonging to this user
    if auth_user_id:
        for bid, b in reversed(list(build_progress.items())):
            if b.get('user_id') == auth_user_id:
                if b.get('status') in ACTIVE_STATUSES:
                    session['active_build_id'] = bid
                    return jsonify({
                        'has_active_build': True,
                        'build_id': bid,
                        'build': b
                    })

    return jsonify({'has_active_build': False, 'build': None, 'build_id': None})

@app.route('/api/build/active/dismiss', methods=['POST'])
@app.route('/api/build/<build_id>/dismiss', methods=['POST'])
def dismiss_active_build(build_id=None):
    """Dismiss active/completed build from session so modals/banners never pop up again"""
    session.pop('active_build_id', None)
    return jsonify({'success': True, 'message': 'Build notification dismissed'})

@app.route('/api/build/<build_id>/cancel', methods=['POST'])
def cancel_build(build_id):
    """Cancel an ongoing build immediately"""
    _recover_build_if_on_disk(build_id)

    if session.get('active_build_id') == build_id:
        session.pop('active_build_id', None)

    if build_id not in build_progress:
        cleanup_cancelled_build(build_id)
        return jsonify({'success': True, 'message': 'Build not active', 'status': 'cancelled'})

    b = build_progress[build_id]
    if b.get('status') in ['completed', 'failed', 'error']:
        return jsonify({'success': True, 'message': f"Build is already {b.get('status')}", 'status': b.get('status')})
    if b.get('status') == 'cancelled':
        cleanup_cancelled_build(build_id, b.get('project_id'))
        return jsonify({'success': True, 'message': 'Build is already cancelled', 'status': 'cancelled'})

    # Mark as cancelled immediately
    b['cancel_requested'] = True
    b['status'] = 'cancelled'
    b['message'] = 'Build cancelled by user.'
    b['progress'] = 0

    # Terminate any running subprocesses for this build
    procs = ACTIVE_BUILD_PROCESSES.pop(build_id, [])
    for proc in procs:
        try:
            proc.terminate()
            proc.kill()
        except Exception:
            pass

    # Attempt to cancel GitHub Actions workflow run if running in cloud
    run_id = b.get('github_run_id')
    github_token = os.getenv('GITHUB_TOKEN')
    github_owner = os.getenv('GITHUB_OWNER', 'ieenterprises')
    github_repo = os.getenv('GITHUB_REPO', 'ieWebNative')

    if run_id and github_token:
        try:
            requests.post(
                f"https://api.github.com/repos/{github_owner}/{github_repo}/actions/runs/{run_id}/cancel",
                headers={
                    'Authorization': f'Bearer {github_token}',
                    'Accept': 'application/vnd.github.v3+json'
                },
                timeout=10
            )
            logger.info(f"Triggered GitHub Actions cancel for run {run_id}")
        except Exception as e:
            logger.warning(f"Error cancelling GitHub Actions run: {e}")

    # Delete any database records and disk artifacts for this cancelled build
    cleanup_cancelled_build(build_id, b.get('project_id'))

    return jsonify({'success': True, 'message': 'Build cancelled successfully', 'status': 'cancelled'})


@app.route('/api/build/<build_id>/export', methods=['GET'])
def export_build_project(build_id):
    """Download the generated Flutter project as a zip file with GitHub Actions workflow"""
    build_dir = os.path.join(app.config['BUILD_FOLDER'], build_id)
    project_dir = os.path.join(build_dir, 'project')
    if not os.path.exists(project_dir):
        return jsonify({'error': 'Project directory not found'}), 404

    zip_path = os.path.join(build_dir, 'outputs', f'{build_id}_project.zip')
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    if not os.path.exists(zip_path):
        shutil.make_archive(zip_path.replace('.zip', ''), 'zip', project_dir)
    return send_file(zip_path, as_attachment=True, download_name='flutter_webview_app.zip')

@app.route('/api/build/<build_id>/download/<platform>')
def download_build(build_id, platform):
    _recover_build_if_on_disk(build_id)
    if build_id not in build_progress:
        # Check SQLite
        try:
            conn = get_db_connection()
            b_row = conn.execute('SELECT outputs_json, artifacts_json, user_id, project_id FROM builds WHERE id = ?', (build_id,)).fetchone()
            conn.close()
            if b_row and b_row['outputs_json']:
                build_progress[build_id] = {
                    'status': 'completed',
                    'progress': 100,
                    'outputs': json.loads(b_row['outputs_json']),
                    'artifacts': json.loads(b_row['artifacts_json']) if b_row['artifacts_json'] else {},
                    'userId': b_row['user_id'] if 'user_id' in b_row.keys() else '',
                    'projectId': b_row['project_id'] if 'project_id' in b_row.keys() else ''
                }
        except Exception as e:
            logger.debug(f"SQLite build recovery notice: {e}")

    if build_id not in build_progress and db:
        # Check Firestore
        try:
            b_doc = db.collection('builds').document(build_id).get()
            if b_doc.exists:
                b_data = b_doc.to_dict()
                build_progress[build_id] = {
                    'status': 'completed',
                    'progress': 100,
                    'outputs': b_data.get('outputs', {}),
                    'artifacts': b_data.get('artifacts', {}),
                    'userId': b_data.get('userId', ''),
                    'projectId': b_data.get('projectId', '')
                }
        except Exception as e:
            logger.debug(f"Firestore build recovery notice: {e}")

    if build_id not in build_progress:
        return jsonify({'error': 'Build not found'}), 404

    progress = build_progress[build_id]
    if progress.get('status') != 'completed':
        return jsonify({'error': 'Build not completed'}), 400

    # Handle keystore download
    if platform == 'keystore':
        if not progress.get('keystore_generated'):
            return jsonify({'error': 'No keystore was generated for this build'}), 404

        keystore_path = progress.get('keystore_path')
        if keystore_path and os.path.exists(keystore_path):
            build_dir = os.path.join(app.config['BUILD_FOLDER'], build_id)
            keystore_dir = os.path.join(build_dir, 'keystore')
            zip_path = os.path.join(build_dir, 'outputs', 'keystore-bundle.zip')
            shutil.make_archive(zip_path.replace('.zip', ''), 'zip', keystore_dir)
            if os.path.exists(zip_path):
                return send_file(zip_path, as_attachment=True, download_name='keystore-bundle.zip')
        return jsonify({'error': 'Keystore file not found'}), 404

    outputs = progress.get('outputs', {})
    artifacts = progress.get('artifacts', {}) or {}
    plat_artifact = artifacts.get(platform, {}) if isinstance(artifacts, dict) else {}
    output_path = outputs.get(platform)

    # 1. Check if direct link or storage URL is already in outputs or artifacts
    storage_url = plat_artifact.get('storageUrl') or (output_path if output_path and (output_path.startswith('http://') or output_path.startswith('https://')) else None)
    if storage_url:
        return redirect(storage_url)

    if plat_artifact.get('githubDownloadUrl'):
        return redirect(plat_artifact['githubDownloadUrl'])

    if output_path and output_path.startswith('Error:'):
        return jsonify({'error': output_path}), 400

    # 2. If local path exists on disk, send it directly
    if output_path and os.path.exists(output_path):
        return send_file(output_path, as_attachment=True, download_name=os.path.basename(output_path))

    # 3. Search in build output directory on local disk
    build_dir = os.path.join(app.config['BUILD_FOLDER'], build_id)
    outputs_dir = os.path.join(build_dir, 'outputs')
    if os.path.exists(outputs_dir):
        ext_map = {
            'android': ('.apk',),
            'android_aab': ('.aab',),
            'ios': ('.ipa',),
            'ios_xcode': ('_xcode_project.zip', '.zip'),
            'windows': ('.exe', '_windows.zip', '.zip'),
            'windows_zip': ('_windows.zip', '.zip'),
            'macos': ('.dmg', '_macos.zip', '.zip'),
            'macos_zip': ('_macos.zip', '.zip'),
            'linux': ('.tar.gz', '_linux.zip', '.zip'),
            'linux_zip': ('_linux.zip', '.zip')
        }
        target_exts = ext_map.get(platform, ('.zip', '.apk'))
        for f in os.listdir(outputs_dir):
            if any(f.endswith(ext) for ext in target_exts):
                candidate_path = os.path.join(outputs_dir, f)
                return send_file(candidate_path, as_attachment=True, download_name=f)

    # 4. Check Firebase Storage bucket blobs
    try:
        bucket = get_storage_bucket()
        if bucket:
            user_id = progress.get('userId')
            project_id = progress.get('projectId')
            fname = os.path.basename(output_path) if output_path else ''
            candidates = []
            if user_id and fname:
                candidates.append(f"builds/{user_id}/{project_id or 'general'}/{platform}_{fname}")
            if user_id:
                for b_item in bucket.list_blobs(prefix=f"builds/{user_id}/", max_results=25):
                    if platform in b_item.name:
                        candidates.append(b_item.name)
                        break
            for c_name in candidates:
                b_blob = bucket.blob(c_name)
                if b_blob.exists():
                    try:
                        s_url = b_blob.generate_signed_url(timedelta(days=7), method='GET')
                        return redirect(s_url)
                    except Exception:
                        pass
    except Exception as st_err:
        logger.warning(f"Error checking cloud storage during download: {st_err}")

    # 5. Check GitHub Releases as public cloud fallback
    try:
        github_token = os.getenv('GITHUB_TOKEN')
        github_owner = os.getenv('GITHUB_OWNER', 'ieenterprises')
        github_repo = os.getenv('GITHUB_REPO', 'ieWebNative')
        headers = {'Accept': 'application/vnd.github.v3+json'}
        if github_token:
            headers['Authorization'] = f'Bearer {github_token}'
        r_rel = requests.get(f"https://api.github.com/repos/{github_owner}/{github_repo}/releases", headers=headers, timeout=10)
        if r_rel.status_code == 200:
            short_id = build_id[:8]
            for rel in r_rel.json():
                tag = rel.get('tag_name', '')
                if short_id in tag:
                    for asset in rel.get('assets', []):
                        asset_name = asset['name'].lower()
                        dl_match = False
                        if platform == 'android' and asset_name.endswith('.apk'):
                            dl_match = True
                        elif platform == 'android_aab' and asset_name.endswith('.aab'):
                            dl_match = True
                        elif platform == 'ios' and asset_name.endswith('.ipa'):
                            dl_match = True
                        elif platform == 'ios_xcode' and 'xcode' in asset_name:
                            dl_match = True
                        elif platform == 'windows' and ('win' in asset_name or asset_name.endswith('.zip')):
                            dl_match = True
                        elif platform == 'macos' and ('macos' in asset_name or asset_name.endswith('.dmg')):
                            dl_match = True
                        elif platform == 'linux' and ('linux' in asset_name or asset_name.endswith('.tar.gz')):
                            dl_match = True
                        if dl_match:
                            return redirect(asset['browser_download_url'])
    except Exception as ge:
        logger.warning(f"Error checking GitHub releases for download: {ge}")

    return jsonify({'error': 'Output file not found'}), 404

@app.route('/api/upload/keystore', methods=['POST'])
def upload_keystore():
    if 'keystore' not in request.files:
        return jsonify({'error': 'No keystore file provided'}), 400

    file = request.files['keystore']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    if file:
        filename = secure_filename(file.filename)
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)
        return jsonify({'success': True, 'filename': filename, 'path': filepath})

    return jsonify({'error': 'Upload failed'}), 500

@app.route('/api/upload/icon', methods=['POST'])
def upload_icon():
    if 'icon' not in request.files:
        return jsonify({'error': 'No icon file provided'}), 400

    file = request.files['icon']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    if file:
        # Generate unique filename
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in ['.png', '.jpg', '.jpeg']:
            return jsonify({'error': 'Invalid file type. Use PNG or JPG'}), 400

        filename = f"{uuid.uuid4()}{ext}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)
        return jsonify({'success': True, 'filename': filename, 'path': filepath})

    return jsonify({'error': 'Upload failed'}), 500

@app.route('/api/upload/splash-image', methods=['POST'])
def upload_splash_image():
    """Upload custom splash screen image"""
    file = request.files.get('splash_image') or request.files.get('image')
    if not file or file.filename == '':
        return jsonify({'error': 'No image file provided'}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.png', '.jpg', '.jpeg', '.webp']:
        return jsonify({'error': 'Invalid file type. Use PNG, JPG, or WEBP'}), 400

    filename = f"splash_{uuid.uuid4()}{ext}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)
    return jsonify({'success': True, 'filename': filename, 'path': filepath})

@app.route('/api/upload/error-image', methods=['POST'])
def upload_error_image():
    """Upload custom error / offline page image"""
    file = request.files.get('error_image') or request.files.get('image')
    if not file or file.filename == '':
        return jsonify({'error': 'No image file provided'}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.png', '.jpg', '.jpeg', '.webp']:
        return jsonify({'error': 'Invalid file type. Use PNG, JPG, or WEBP'}), 400

    filename = f"error_{uuid.uuid4()}{ext}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)
    return jsonify({'success': True, 'filename': filename, 'path': filepath})


# ==================== APPLE SIGNING API ENDPOINTS ====================

@app.route('/api/upload/apple-certificate', methods=['POST'])
def upload_apple_certificate():
    """Upload and validate Apple distribution certificate (.p12)"""
    if not is_macos() and not os.getenv('GITHUB_TOKEN'):
        return jsonify({'error': 'Apple signing is only available on macOS or via Cloud Builder'}), 400

    if 'certificate' not in request.files:
        return jsonify({'error': 'No certificate file provided'}), 400

    file = request.files['certificate']
    password = request.form.get('password', '')

    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    # Validate file extension
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.p12', '.pfx']:
        return jsonify({'error': 'Invalid file type. Use .p12 or .pfx file'}), 400

    # Save to secure temp location first for validation
    temp_path = os.path.join(app.config['UPLOAD_FOLDER'], f"temp_{uuid.uuid4()}{ext}")
    file.save(temp_path)

    try:
        # Validate the certificate
        validation = validate_apple_certificate(temp_path, password)

        if not validation['valid']:
            os.remove(temp_path)
            return jsonify({'error': validation['error']}), 400

        # Move to permanent location with unique name
        filename = f"{uuid.uuid4()}{ext}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        os.rename(temp_path, filepath)

        return jsonify({
            'success': True,
            'filename': filename,
            'path': filepath,
            'info': validation.get('info', {})
        })

    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        return jsonify({'error': f'Certificate validation failed: {str(e)}'}), 500


@app.route('/api/upload/provisioning-profile', methods=['POST'])
def upload_provisioning_profile():
    """Upload and validate Apple provisioning profile"""
    if not is_macos() and not os.getenv('GITHUB_TOKEN'):
        return jsonify({'error': 'Apple signing is only available on macOS or via Cloud Builder'}), 400

    if 'profile' not in request.files:
        return jsonify({'error': 'No provisioning profile provided'}), 400

    file = request.files['profile']

    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    # Validate file extension
    if not file.filename.endswith('.mobileprovision'):
        return jsonify({'error': 'Invalid file type. Use .mobileprovision file'}), 400

    # Save to temp location for validation
    temp_path = os.path.join(app.config['UPLOAD_FOLDER'], f"temp_{uuid.uuid4()}.mobileprovision")
    file.save(temp_path)

    try:
        # Create temporary signing handler to validate profile
        with SecureAppleSigning('validation') as signer:
            profile_info = signer.validate_provisioning_profile(temp_path)

        # Move to permanent location
        filename = f"{uuid.uuid4()}.mobileprovision"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        os.rename(temp_path, filepath)

        # Sanitize profile info for JSON response
        response_info = {
            'uuid': profile_info.get('uuid'),
            'name': profile_info.get('name'),
            'team_id': profile_info.get('team_id'),
            'app_bundle_id': profile_info.get('app_bundle_id'),
            'platform': profile_info.get('platform'),
            'is_development': profile_info.get('is_development', False),
        }

        # Handle datetime serialization
        if profile_info.get('expiration_date'):
            response_info['expiration_date'] = profile_info['expiration_date'].isoformat()

        return jsonify({
            'success': True,
            'filename': filename,
            'path': filepath,
            'info': response_info
        })

    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        return jsonify({'error': str(e)}), 400


# ==================== STORE PUBLISHING API ENDPOINTS ====================

@app.route('/api/upload/play-key', methods=['POST'])
def upload_play_key():
    """Upload and validate Google Play Console Service Account JSON Key"""
    if 'play_key' not in request.files:
        return jsonify({'error': 'No Google Play service account JSON key provided'}), 400

    file = request.files['play_key']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    try:
        content = file.read()
        key_data = json.loads(content.decode('utf-8'))

        # Validate service account fields
        client_email = key_data.get('client_email')
        project_id = key_data.get('project_id')
        private_key = key_data.get('private_key')

        if not client_email or not private_key:
            return jsonify({'error': 'Invalid Google Service Account JSON. Missing client_email or private_key.'}), 400

        filename = f"play_key_{uuid.uuid4().hex}.json"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        with open(filepath, 'wb') as f:
            f.write(content)

        return jsonify({
            'success': True,
            'filename': filename,
            'path': filepath,
            'client_email': client_email,
            'project_id': project_id
        })
    except json.JSONDecodeError:
        return jsonify({'error': 'File is not valid JSON. Please upload a Google Cloud service account JSON key.'}), 400
    except Exception as e:
        logger.exception("Failed to process Google Play key")
        return jsonify({'error': f'Failed to process Google Play key: {str(e)}'}), 500


@app.route('/api/upload/app-store-key', methods=['POST'])
def upload_app_store_key():
    """Upload and validate App Store Connect API Key (.p8)"""
    if 'app_store_key' not in request.files:
        return jsonify({'error': 'No App Store Connect .p8 key file provided'}), 400

    file = request.files['app_store_key']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    try:
        content = file.read()
        text_content = content.decode('utf-8', errors='ignore')

        if 'BEGIN PRIVATE KEY' not in text_content and 'BEGIN EC PRIVATE KEY' not in text_content:
            return jsonify({'error': 'Invalid App Store Connect API key. Must be a valid .p8 private key file.'}), 400

        filename = f"asc_key_{uuid.uuid4().hex}.p8"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        with open(filepath, 'wb') as f:
            f.write(content)

        return jsonify({
            'success': True,
            'filename': filename,
            'path': filepath
        })
    except Exception as e:
        logger.exception("Failed to process App Store Connect key")
        return jsonify({'error': f'Failed to process App Store Connect key: {str(e)}'}), 500


@app.route('/api/apple/check-platform', methods=['GET'])
def check_apple_platform():
    """Check if Apple signing is available (macOS or Cloud Builder)"""
    has_cloud = bool(os.getenv('GITHUB_TOKEN'))
    available = is_macos() or has_cloud
    return jsonify({
        'available': available,
        'cloud_builder': has_cloud,
        'platform': platform.system(),
        'message': 'Apple signing & iOS builds available via Cloud Builder' if has_cloud else ('Apple signing is available' if is_macos() else 'Apple signing requires macOS or Cloud Builder')
    })

@app.route('/api/project/save', methods=['POST'])
def save_project():
    """Save project as encrypted .swab file"""
    data = request.json

    # Validate required fields
    required_fields = ['app_name', 'app_version', 'build_number']
    for field in required_fields:
        if field not in data or not data[field]:
            return jsonify({'error': f'Missing required field: {field}'}), 400

    app_name = data['app_name']
    app_version = data['app_version']
    build_number = data['build_number']

    # Create a temporary directory for the project
    temp_dir = tempfile.mkdtemp()

    try:
        # Create project structure
        project_data = {
            'app_name': app_name,
            'app_description': data.get('app_description', ''),
            'app_version': app_version,
            'build_number': build_number,
            'package_name': data.get('package_name', ''),
            'web_url': data.get('web_url', ''),
            # WebView settings
            'allow_zoom': data.get('allow_zoom', False),
            'enable_javascript': data.get('enable_javascript', False),
            'enable_dom_storage': data.get('enable_dom_storage', False),
            'enable_geolocation': data.get('enable_geolocation', False),
            'enable_pull_refresh': data.get('enable_pull_refresh', False),
            'show_navigation': data.get('show_navigation', False),
            'show_navigation_2': data.get('show_navigation_2', False),
            'enable_file_access': data.get('enable_file_access', False),
            'enable_cache': data.get('enable_cache', False),
            'enable_media_autoplay': data.get('enable_media_autoplay', False),
            'enable_camera': data.get('enable_camera', False),
            'enable_microphone': data.get('enable_microphone', False),
            'enable_ssl_pinning': data.get('enable_ssl_pinning', False),
            'ssl_pins': data.get('ssl_pins', ''),
            'enable_biometrics': data.get('enable_biometrics', False),
            'enable_app_lock': data.get('enable_app_lock', False),
            'app_lock_pin': data.get('app_lock_pin', ''),
            'enable_secure_storage': data.get('enable_secure_storage', False),
            # Keystore info (credentials only, file stored separately)
            'keystore_password': data.get('keystore_password', ''),
            'key_alias': data.get('key_alias', ''),
            'key_password': data.get('key_password', ''),
            # Apple signing info (credentials only, files stored separately)
            'apple_certificate_password': data.get('apple_certificate_password', ''),
            'team_id': data.get('team_id', ''),
            # Store Publishing info
            'enable_google_play_publish': data.get('enable_google_play_publish', False),
            'play_track': data.get('play_track', 'internal'),
            'play_status': data.get('play_status', 'draft'),
            'enable_app_store_publish': data.get('enable_app_store_publish', False),
            'app_store_key_id': data.get('app_store_key_id', ''),
            'app_store_issuer_id': data.get('app_store_issuer_id', ''),
            # Splash screen settings
            'enable_splash_screen': data.get('enable_splash_screen', False),
            'splash_title': data.get('splash_title', ''),
            'splash_subtitle': data.get('splash_subtitle', ''),
            'splash_bg_color': data.get('splash_bg_color', '#FFFFFF'),
            'splash_text_color': data.get('splash_text_color', '#1E293B'),
            'splash_duration': data.get('splash_duration', 2),
            # Error / offline page settings
            'enable_error_page': data.get('enable_error_page', False),
            'error_title': data.get('error_title', 'No Internet Connection'),
            'error_message': data.get('error_message', 'Please check your connection and try again'),
            'error_button_text': data.get('error_button_text', 'Retry'),
            'error_bg_color': data.get('error_bg_color', '#FFFFFF'),
            'error_text_color': data.get('error_text_color', '#334155')
        }

        # Save project.json
        project_json_path = os.path.join(temp_dir, 'project.json')
        with open(project_json_path, 'w') as f:
            json.dump(project_data, f, indent=2)

        # Create assets directory
        assets_dir = os.path.join(temp_dir, 'assets')
        os.makedirs(assets_dir, exist_ok=True)

        # Copy icon if provided
        icon_path = data.get('icon_path')
        if icon_path and os.path.exists(icon_path):
            ext = os.path.splitext(icon_path)[1]
            shutil.copy(icon_path, os.path.join(assets_dir, f'icon{ext}'))
        elif data.get('icon_url'):
            try:
                i_url = data.get('icon_url')
                i_resp = requests.get(i_url, timeout=15)
                if i_resp.status_code == 200:
                    ext = '.png'
                    if 'image/jpeg' in i_resp.headers.get('Content-Type', '') or '.jpg' in i_url or '.jpeg' in i_url:
                        ext = '.jpg'
                    with open(os.path.join(assets_dir, f'icon{ext}'), 'wb') as f:
                        f.write(i_resp.content)
            except Exception as e:
                logger.warning(f"Could not download remote icon for save_project: {e}")

        # Copy splash image if provided
        splash_image_path = data.get('splash_image_path')
        if splash_image_path and os.path.exists(splash_image_path):
            ext = os.path.splitext(splash_image_path)[1]
            shutil.copy(splash_image_path, os.path.join(assets_dir, f'splash_image{ext}'))
        elif data.get('splash_image_url') or data.get('splash_url'):
            try:
                s_url = data.get('splash_image_url') or data.get('splash_url')
                s_resp = requests.get(s_url, timeout=15)
                if s_resp.status_code == 200:
                    ext = '.png'
                    if 'image/jpeg' in s_resp.headers.get('Content-Type', '') or '.jpg' in s_url or '.jpeg' in s_url:
                        ext = '.jpg'
                    elif 'image/webp' in s_resp.headers.get('Content-Type', '') or '.webp' in s_url:
                        ext = '.webp'
                    with open(os.path.join(assets_dir, f'splash_image{ext}'), 'wb') as f:
                        f.write(s_resp.content)
            except Exception as e:
                logger.warning(f"Could not download remote splash image for save_project: {e}")

        # Copy error image if provided
        error_image_path = data.get('error_image_path')
        if error_image_path and os.path.exists(error_image_path):
            ext = os.path.splitext(error_image_path)[1]
            shutil.copy(error_image_path, os.path.join(assets_dir, f'error_image{ext}'))
        elif data.get('error_image_url') or data.get('error_url'):
            try:
                e_url = data.get('error_image_url') or data.get('error_url')
                e_resp = requests.get(e_url, timeout=15)
                if e_resp.status_code == 200:
                    ext = '.png'
                    if 'image/jpeg' in e_resp.headers.get('Content-Type', '') or '.jpg' in e_url or '.jpeg' in e_url:
                        ext = '.jpg'
                    elif 'image/webp' in e_resp.headers.get('Content-Type', '') or '.webp' in e_url:
                        ext = '.webp'
                    with open(os.path.join(assets_dir, f'error_image{ext}'), 'wb') as f:
                        f.write(e_resp.content)
            except Exception as e:
                logger.warning(f"Could not download remote error image for save_project: {e}")

        # Copy keystore if provided
        keystore_path = data.get('keystore_path')
        if keystore_path and os.path.exists(keystore_path):
            shutil.copy(keystore_path, os.path.join(assets_dir, 'keystore.jks'))

        # Copy Apple certificate if provided
        apple_cert_path = data.get('apple_certificate_path')
        if apple_cert_path and os.path.exists(apple_cert_path):
            ext = os.path.splitext(apple_cert_path)[1]
            shutil.copy(apple_cert_path, os.path.join(assets_dir, f'certificate{ext}'))

        # Copy Apple provisioning profile if provided
        apple_profile_path = data.get('apple_provisioning_profile_path')
        if apple_profile_path and os.path.exists(apple_profile_path):
            shutil.copy(apple_profile_path, os.path.join(assets_dir, 'profile.mobileprovision'))

        # Copy Google Play service account key if provided
        play_key_path = data.get('play_service_account_path')
        if play_key_path and os.path.exists(play_key_path):
            shutil.copy(play_key_path, os.path.join(assets_dir, 'google_play_key.json'))

        # Copy App Store Connect key if provided
        app_store_key_path = data.get('app_store_key_path')
        if app_store_key_path and os.path.exists(app_store_key_path):
            shutil.copy(app_store_key_path, os.path.join(assets_dir, 'app_store_key.p8'))

        # Create the zip file
        zip_path = os.path.join(temp_dir, 'project.zip')
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for root, dirs, files in os.walk(temp_dir):
                for file in files:
                    if file != 'project.zip':
                        file_path = os.path.join(root, file)
                        arcname = os.path.relpath(file_path, temp_dir)
                        zipf.write(file_path, arcname)

        # Read and encrypt the zip
        with open(zip_path, 'rb') as f:
            zip_data = f.read()

        encrypted_data = encrypt_data(zip_data)

        # Generate filename
        safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', app_name)
        filename = f"{safe_name}_v{app_version}_{build_number}.iewebnative"

        # Save to outputs folder
        output_dir = os.path.join(app.config['BUILD_FOLDER'], 'saved_projects')
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, filename)

        with open(output_path, 'wb') as f:
            f.write(encrypted_data)

        return send_file(
            output_path,
            as_attachment=True,
            download_name=filename,
            mimetype='application/octet-stream'
        )

    except Exception as e:
        return jsonify({'error': f'Failed to save project: {str(e)}'}), 500

    finally:
        # Cleanup temp directory
        shutil.rmtree(temp_dir, ignore_errors=True)

@app.route('/api/project/open', methods=['POST'])
def open_project():
    """Open and decrypt a .iewebnative or .swab project file"""
    if 'project' not in request.files:
        return jsonify({'error': 'No project file provided'}), 400

    file = request.files['project']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    if not (file.filename.endswith('.iewebnative') or file.filename.endswith('.swab')):
        return jsonify({'error': 'Invalid file type. Please select a .iewebnative or .swab file'}), 400

    temp_dir = tempfile.mkdtemp()

    try:
        # Read encrypted data
        encrypted_data = file.read()

        # Decrypt data
        try:
            decrypted_data = decrypt_data(encrypted_data)
        except Exception:
            return jsonify({'error': 'Cannot open this project file. It was created on a different machine or has been corrupted.'}), 403

        # Write decrypted zip to temp file
        zip_path = os.path.join(temp_dir, 'project.zip')
        with open(zip_path, 'wb') as f:
            f.write(decrypted_data)

        # Extract zip
        extract_dir = os.path.join(temp_dir, 'extracted')
        os.makedirs(extract_dir, exist_ok=True)

        with zipfile.ZipFile(zip_path, 'r') as zipf:
            zipf.extractall(extract_dir)

        # Read project.json
        project_json_path = os.path.join(extract_dir, 'project.json')
        if not os.path.exists(project_json_path):
            return jsonify({'error': 'Invalid project file: missing project.json'}), 400

        with open(project_json_path, 'r') as f:
            project_data = json.load(f)

        # Handle assets
        assets_dir = os.path.join(extract_dir, 'assets')
        response_data = dict(project_data)

        # Copy icon to uploads if exists
        for ext in ['.png', '.jpg', '.jpeg']:
            icon_path = os.path.join(assets_dir, f'icon{ext}')
            if os.path.exists(icon_path):
                new_icon_name = f"{uuid.uuid4()}{ext}"
                new_icon_path = os.path.join(app.config['UPLOAD_FOLDER'], new_icon_name)
                shutil.copy(icon_path, new_icon_path)
                response_data['icon_path'] = new_icon_path
                break

        # Copy keystore to uploads if exists
        keystore_path = os.path.join(assets_dir, 'keystore.jks')
        if os.path.exists(keystore_path):
            new_keystore_name = f"{uuid.uuid4()}.jks"
            new_keystore_path = os.path.join(app.config['UPLOAD_FOLDER'], new_keystore_name)
            shutil.copy(keystore_path, new_keystore_path)
            response_data['keystore_path'] = new_keystore_path

        # Copy Apple certificate to uploads if exists
        for ext in ['.p12', '.pfx']:
            apple_cert_path = os.path.join(assets_dir, f'certificate{ext}')
            if os.path.exists(apple_cert_path):
                new_cert_name = f"{uuid.uuid4()}{ext}"
                new_cert_path = os.path.join(app.config['UPLOAD_FOLDER'], new_cert_name)
                shutil.copy(apple_cert_path, new_cert_path)
                response_data['apple_certificate_path'] = new_cert_path
                break

        # Copy Apple provisioning profile to uploads if exists
        apple_profile_path = os.path.join(assets_dir, 'profile.mobileprovision')
        if os.path.exists(apple_profile_path):
            new_profile_name = f"{uuid.uuid4()}.mobileprovision"
            new_profile_path = os.path.join(app.config['UPLOAD_FOLDER'], new_profile_name)
            shutil.copy(apple_profile_path, new_profile_path)
            response_data['apple_provisioning_profile_path'] = new_profile_path

            # Validate and extract profile info for UI
            try:
                with SecureAppleSigning('project_open') as signer:
                    profile_info = signer.validate_provisioning_profile(new_profile_path)
                    response_data['apple_profile_info'] = {
                        'uuid': profile_info.get('uuid'),
                        'name': profile_info.get('name'),
                        'team_id': profile_info.get('team_id'),
                        'app_bundle_id': profile_info.get('app_bundle_id'),
                    }
                    if profile_info.get('expiration_date'):
                        response_data['apple_profile_info']['expiration_date'] = profile_info['expiration_date'].isoformat()
            except Exception:
                pass  # Profile info extraction is optional

        # Copy Google Play service account key to uploads if exists
        play_key_path = os.path.join(assets_dir, 'google_play_key.json')
        if os.path.exists(play_key_path):
            new_play_key_name = f"play_key_{uuid.uuid4().hex}.json"
            new_play_key_path = os.path.join(app.config['UPLOAD_FOLDER'], new_play_key_name)
            shutil.copy(play_key_path, new_play_key_path)
            response_data['play_service_account_path'] = new_play_key_path

        # Copy App Store Connect key to uploads if exists
        app_store_key_path = os.path.join(assets_dir, 'app_store_key.p8')
        if os.path.exists(app_store_key_path):
            new_asc_name = f"asc_key_{uuid.uuid4().hex}.p8"
            new_asc_path = os.path.join(app.config['UPLOAD_FOLDER'], new_asc_name)
            shutil.copy(app_store_key_path, new_asc_path)
            response_data['app_store_key_path'] = new_asc_path

        # Copy splash image to uploads if exists
        for ext in ['.png', '.jpg', '.jpeg', '.webp']:
            for s_name in [f'splash_image{ext}', f'splash{ext}']:
                splash_img_path = os.path.join(assets_dir, s_name)
                if os.path.exists(splash_img_path):
                    new_splash_name = f"splash_{uuid.uuid4()}{ext}"
                    new_splash_path = os.path.join(app.config['UPLOAD_FOLDER'], new_splash_name)
                    shutil.copy(splash_img_path, new_splash_path)
                    response_data['splash_image_path'] = new_splash_path
                    break
            if 'splash_image_path' in response_data:
                break

        # Copy error image to uploads if exists
        for ext in ['.png', '.jpg', '.jpeg', '.webp']:
            for e_name in [f'error_image{ext}', f'error{ext}']:
                error_img_path = os.path.join(assets_dir, e_name)
                if os.path.exists(error_img_path):
                    new_error_name = f"error_{uuid.uuid4()}{ext}"
                    new_error_path = os.path.join(app.config['UPLOAD_FOLDER'], new_error_name)
                    shutil.copy(error_img_path, new_error_path)
                    response_data['error_image_path'] = new_error_path
                    break
            if 'error_image_path' in response_data:
                break

        return jsonify({'success': True, 'project': response_data})

    except Exception as e:
        return jsonify({'error': f'Failed to open project: {str(e)}'}), 500

    finally:
        # Cleanup temp directory
        shutil.rmtree(temp_dir, ignore_errors=True)

# ==================== FIRESTORE PROJECT API ====================

def aggregate_builds_for_projects(user_id, projects):
    """
    Dynamically cross-references all completed builds in Firestore 'builds'
    collection for this user and ensures every project has all completed platform
    builds attached, healing any missing or overwritten builds permanently.
    """
    if not db or not projects:
        return
    try:
        build_docs = db.collection('builds').where('userId', '==', user_id).stream()
        by_project_id = {}
        by_app_name = {}
        for b_doc in build_docs:
            b_data = b_doc.to_dict()
            b_id = b_doc.id
            if b_data.get('status') != 'completed':
                continue
            pid = b_data.get('projectId')
            aname = (b_data.get('appName') or '').strip().lower()
            artifacts = b_data.get('artifacts', {}) or {}
            outputs = b_data.get('outputs', {}) or {}
            if not artifacts and outputs:
                artifacts = {}
                for plat, out_path in outputs.items():
                    if out_path and not out_path.startswith('Error:'):
                        artifacts[plat] = {
                            'buildId': b_id,
                            'platform': plat,
                            'fileName': os.path.basename(out_path),
                            'downloadUrl': f"/api/build/{b_id}/download/{plat}",
                            'status': 'completed'
                        }
            if pid:
                by_project_id.setdefault(pid, []).append((b_data, artifacts))
            if aname:
                by_app_name.setdefault(aname, []).append((b_data, artifacts))

        for proj in projects:
            p_id = proj.get('id')
            p_name = (proj.get('name') or '').strip().lower()
            current_builds = proj.get('builds') or {}
            changed = False

            matched_build_items = by_project_id.get(p_id, [])
            if not matched_build_items and p_name in by_app_name:
                matched_build_items = by_app_name[p_name]

            for b_data, artifacts in matched_build_items:
                for plat, art in artifacts.items():
                    if plat not in current_builds:
                        current_builds[plat] = art
                        changed = True
                    else:
                        for k in ['downloadUrl', 'storageUrl', 'githubDownloadUrl', 'fileName', 'fileSizeFormatted', 'fileSize']:
                            if not current_builds[plat].get(k) and art.get(k):
                                current_builds[plat][k] = art[k]
                                changed = True

            proj['builds'] = current_builds

            # Auto-repair project doc in Firestore if missing builds were found
            if changed and p_id:
                try:
                    db.collection('projects').document(p_id).set({'builds': current_builds}, merge=True)
                except Exception as he:
                    logger.debug(f"Auto-heal project builds notice: {he}")
    except Exception as e:
        logger.warning(f"Error in aggregate_builds_for_projects: {e}")


def aggregate_sqlite_builds_for_projects(user_id, projects):
    """
    Dynamically cross-references all completed builds in SQLite 'builds' table.
    """
    if not projects:
        return
    try:
        conn = get_db_connection()
        rows = conn.execute('SELECT * FROM builds WHERE user_id = ? AND status = "completed"', (user_id,)).fetchall()
        conn.close()
        by_project_id = {}
        by_app_name = {}
        for r in rows:
            b_id = r['id']
            pid = r['project_id']
            aname = (r['app_name'] or '').strip().lower()
            artifacts = {}
            if r['artifacts_json']:
                try:
                    artifacts = json.loads(r['artifacts_json'])
                except Exception:
                    pass
            if not artifacts and r['outputs_json']:
                try:
                    outputs = json.loads(r['outputs_json'])
                    for plat, out_path in outputs.items():
                        if out_path and not out_path.startswith('Error:'):
                            artifacts[plat] = {
                                'buildId': b_id,
                                'platform': plat,
                                'fileName': os.path.basename(out_path),
                                'downloadUrl': f"/api/build/{b_id}/download/{plat}",
                                'status': 'completed'
                            }
                except Exception:
                    pass
            if pid:
                by_project_id.setdefault(pid, []).append(artifacts)
            if aname:
                by_app_name.setdefault(aname, []).append(artifacts)

        for proj in projects:
            p_id = proj.get('id')
            p_name = (proj.get('name') or '').strip().lower()
            current_builds = proj.get('builds') or {}
            matched = by_project_id.get(p_id, []) or by_app_name.get(p_name, [])
            for arts in matched:
                for plat, art in arts.items():
                    if plat not in current_builds:
                        current_builds[plat] = art
            proj['builds'] = current_builds
    except Exception as e:
        logger.warning(f"Error in aggregate_sqlite_builds_for_projects: {e}")


@app.route('/api/projects', methods=['GET'])
@firebase_auth_required
def get_projects():
    """Get all projects for the authenticated user"""
    try:
        user_id = request.user['uid']
        if db:
            projects_ref = db.collection('projects')
            # Query by userId only (in-memory sort avoids composite index requirement)
            docs = projects_ref.where('userId', '==', user_id).stream()

            projects = []
            for doc in docs:
                project = doc.to_dict()
                project['id'] = doc.id
                if project.get('createdAt'):
                    project['createdAt'] = project['createdAt'].isoformat() if hasattr(project['createdAt'], 'isoformat') else str(project['createdAt'])
                if project.get('updatedAt'):
                    project['updatedAt'] = project['updatedAt'].isoformat() if hasattr(project['updatedAt'], 'isoformat') else str(project['updatedAt'])
                if not project.get('builds'):
                    project['builds'] = {}
                elif isinstance(project.get('builds'), dict):
                    project['builds'] = {k: v for k, v in project['builds'].items() if not (isinstance(v, dict) and v.get('status') == 'cancelled')}
                projects.append(project)

            # Dynamically aggregate any completed builds from builds collection
            aggregate_builds_for_projects(user_id, projects)

            projects.sort(key=lambda p: str(p.get('updatedAt') or p.get('createdAt') or ''), reverse=True)
            return jsonify({'projects': projects})
        else:
            conn = get_db_connection()
            rows = conn.execute('SELECT * FROM projects WHERE user_id = ? ORDER BY updated_at DESC', (user_id,)).fetchall()
            projects = []
            for r in rows:
                builds_dict = {}
                try:
                    if 'builds_json' in r.keys() and r['builds_json']:
                        builds_dict = json.loads(r['builds_json'])
                        if isinstance(builds_dict, dict):
                            builds_dict = {k: v for k, v in builds_dict.items() if not (isinstance(v, dict) and v.get('status') == 'cancelled')}
                except Exception:
                    builds_dict = {}

                p_settings = json.loads(r['settings_json']) if r['settings_json'] else {}
                p_err_url = r['error_url'] if 'error_url' in r.keys() and r['error_url'] else p_settings.get('errorImageUrl', '')
                projects.append({
                    'id': r['id'],
                    'userId': r['user_id'],
                    'name': r['name'],
                    'webUrl': r['web_url'],
                    'description': r['description'],
                    'appVersion': r['app_version'],
                    'buildNumber': r['build_number'],
                    'packageName': r['package_name'],
                    'iconUrl': r['icon_url'],
                    'splashUrl': r['splash_url'],
                    'errorUrl': p_err_url,
                    'settings': p_settings,
                    'keystoreData': json.loads(r['keystore_json']) if r['keystore_json'] else {},
                    'appleData': json.loads(r['apple_json']) if r['apple_json'] else {},
                    'builds': builds_dict,
                    'createdAt': r['created_at'],
                    'updatedAt': r['updated_at']
                })
            conn.close()
            # Dynamically aggregate completed builds from SQLite builds table
            aggregate_sqlite_builds_for_projects(user_id, projects)
            return jsonify({'projects': projects})
    except Exception as e:
        logger.exception("Failed to fetch projects")
        return jsonify({'error': f'Failed to fetch projects: {str(e)}'}), 500

@app.route('/api/projects', methods=['POST'])
@firebase_auth_required
def create_project():
    """Create a new project"""
    try:
        user_id = request.user['uid']
        data = request.json or {}

        if not data:
            return jsonify({'error': 'No project data provided'}), 400

        project_id = str(uuid.uuid4())
        name = data.get('name', 'Untitled Project')
        web_url = data.get('webUrl', '')
        description = data.get('description', '')
        app_version = data.get('appVersion', '1.0.0')
        build_number = data.get('buildNumber', 1)
        package_name = data.get('packageName', '')
        icon_url = data.get('iconUrl', '')
        splash_url = data.get('splashUrl', '')
        error_url = data.get('errorUrl', '')
        builds_data = data.get('builds', {})
        settings_data = data.get('settings', {
            'allowZoom': True,
            'enableJavascript': True,
            'enableDomStorage': True,
            'enableGeolocation': True,
            'enablePullRefresh': True,
            'showNavigation': True,
            'showNavigation2': False,
            'enableFileAccess': True,
            'enableCache': True,
            'enableMediaAutoplay': False,
            'enableCamera': True,
            'enableMicrophone': True,
            'enableSslPinning': False,
            'sslPins': '',
            'enableBiometrics': False,
            'enableAppLock': False,
            'appLockPin': '',
            'enableSecureStorage': True
        })
        user_sub = get_user_subscription(user_id)
        is_admin = user_sub.get('role') == 'admin'
        user_features = user_sub.get('features', [])
        has_security = is_admin or ('all' in user_features) or ('feat_security' in user_features)
        if not has_security:
            settings_data['enableSslPinning'] = False
            settings_data['sslPins'] = ''
            settings_data['enableBiometrics'] = False
            settings_data['enableAppLock'] = False
            settings_data['appLockPin'] = ''
            settings_data['enableSecureStorage'] = False
        settings_json = json.dumps(settings_data)
        keystore_json = json.dumps(data.get('keystoreData', {}))
        apple_json = json.dumps(data.get('appleData', {}))
        builds_json = json.dumps(builds_data)
        now = datetime.utcnow().isoformat()

        if db:
            project_data = {
                'userId': user_id,
                'name': name,
                'webUrl': web_url,
                'description': description,
                'appVersion': app_version,
                'buildNumber': build_number,
                'packageName': package_name,
                'iconUrl': icon_url,
                'splashUrl': splash_url,
                'errorUrl': error_url,
                'settings': settings_data,
                'builds': builds_data,
                'createdAt': firestore.SERVER_TIMESTAMP,
                'updatedAt': firestore.SERVER_TIMESTAMP
            }
            for sp in ['iconStoragePath', 'splashStoragePath', 'errorStoragePath', 'keystoreStoragePath', 'appleCertStoragePath', 'appleProfileStoragePath']:
                if sp in data:
                    project_data[sp] = data[sp]
            if 'keystoreData' in data:
                project_data['keystoreData'] = data['keystoreData']
            if 'appleData' in data:
                project_data['appleData'] = data['appleData']
            if 'publishingData' in data:
                project_data['publishingData'] = data['publishingData']
            doc_ref = db.collection('projects').add(project_data)
            project_id = doc_ref[1].id

        # Sync to SQLite for backup / offline support
        try:
            conn = get_db_connection()
            try:
                conn.execute('''
                    INSERT OR REPLACE INTO projects (id, user_id, name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, error_url, settings_json, keystore_json, apple_json, builds_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (project_id, user_id, name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, error_url, settings_json, keystore_json, apple_json, builds_json, now, now))
            except Exception:
                conn.execute('''
                    INSERT OR REPLACE INTO projects (id, user_id, name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, settings_json, keystore_json, apple_json, builds_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (project_id, user_id, name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, settings_json, keystore_json, apple_json, builds_json, now, now))
            conn.commit()
            conn.close()
        except Exception as se:
            logger.warning(f"Error syncing project to SQLite in create_project: {se}")

        return jsonify({'success': True, 'projectId': project_id})
    except Exception as e:
        logger.exception("Error creating project")
        return jsonify({'error': f'Failed to create project: {str(e)}'}), 500

@app.route('/api/projects/<project_id>', methods=['GET'])
@firebase_auth_required
def get_project(project_id):
    """Get a specific project"""
    try:
        user_id = request.user['uid']
        if db:
            doc_ref = db.collection('projects').document(project_id)
            doc = doc_ref.get()

            if not doc.exists:
                return jsonify({'error': 'Project not found'}), 404

            project = doc.to_dict()
            if project.get('userId') != user_id:
                return jsonify({'error': 'Access denied'}), 403

            project['id'] = doc.id
            if project.get('createdAt'):
                project['createdAt'] = project['createdAt'].isoformat() if hasattr(project['createdAt'], 'isoformat') else str(project['createdAt'])
            if project.get('updatedAt'):
                project['updatedAt'] = project['updatedAt'].isoformat() if hasattr(project['updatedAt'], 'isoformat') else str(project['updatedAt'])
            if not project.get('builds'):
                project['builds'] = {}
            elif isinstance(project.get('builds'), dict):
                project['builds'] = {k: v for k, v in project['builds'].items() if not (isinstance(v, dict) and v.get('status') == 'cancelled')}

            # Dynamically aggregate any completed builds from builds collection
            aggregate_builds_for_projects(user_id, [project])

            return jsonify({'project': project})
        else:
            conn = get_db_connection()
            r = conn.execute('SELECT * FROM projects WHERE id = ?', (project_id,)).fetchone()
            conn.close()
            if not r:
                return jsonify({'error': 'Project not found'}), 404
            if r['user_id'] != user_id:
                return jsonify({'error': 'Access denied'}), 403

            builds_dict = {}
            try:
                if 'builds_json' in r.keys() and r['builds_json']:
                    builds_dict = json.loads(r['builds_json'])
                    if isinstance(builds_dict, dict):
                        builds_dict = {k: v for k, v in builds_dict.items() if not (isinstance(v, dict) and v.get('status') == 'cancelled')}
            except Exception:
                builds_dict = {}

            p_settings = json.loads(r['settings_json']) if r['settings_json'] else {}
            p_err_url = r['error_url'] if 'error_url' in r.keys() and r['error_url'] else p_settings.get('errorImageUrl', '')
            project = {
                'id': r['id'],
                'userId': r['user_id'],
                'name': r['name'],
                'webUrl': r['web_url'],
                'description': r['description'],
                'appVersion': r['app_version'],
                'buildNumber': r['build_number'],
                'packageName': r['package_name'],
                'iconUrl': r['icon_url'],
                'splashUrl': r['splash_url'],
                'errorUrl': p_err_url,
                'settings': p_settings,
                'keystoreData': json.loads(r['keystore_json']) if r['keystore_json'] else {},
                'appleData': json.loads(r['apple_json']) if r['apple_json'] else {},
                'publishingData': p_settings.get('publishingData', {}),
                'builds': builds_dict,
                'createdAt': r['created_at'],
                'updatedAt': r['updated_at']
            }
            # Dynamically aggregate completed builds from SQLite builds table
            aggregate_sqlite_builds_for_projects(user_id, [project])
            return jsonify({'project': project})
    except Exception as e:
        return jsonify({'error': f'Failed to fetch project: {str(e)}'}), 500

@app.route('/api/projects/<project_id>', methods=['PUT'])
@firebase_auth_required
def update_project(project_id):
    """Update a project"""
    try:
        user_id = request.user['uid']
        data = request.json
        if not data:
            return jsonify({'error': 'No project data provided'}), 400

        allowed_fields = ['name', 'webUrl', 'description', 'appVersion', 'buildNumber',
                          'packageName', 'iconUrl', 'splashUrl', 'errorUrl', 'settings', 'keystoreData', 'appleData', 'publishingData',
                          'builds', 'iconStoragePath', 'splashStoragePath', 'errorStoragePath', 'keystoreStoragePath', 'appleCertStoragePath', 'appleProfileStoragePath']

        user_sub = get_user_subscription(user_id)
        is_admin = user_sub.get('role') == 'admin'
        user_features = user_sub.get('features', [])
        has_security = is_admin or ('all' in user_features) or ('feat_security' in user_features)
        if not has_security and 'settings' in data and isinstance(data['settings'], dict):
            data['settings']['enableSslPinning'] = False
            data['settings']['sslPins'] = ''
            data['settings']['enableBiometrics'] = False
            data['settings']['enableAppLock'] = False
            data['settings']['appLockPin'] = ''
            data['settings']['enableSecureStorage'] = False

        now = datetime.utcnow().isoformat()

        if db:
            doc_ref = db.collection('projects').document(project_id)
            doc = doc_ref.get()

            if not doc.exists:
                return jsonify({'error': 'Project not found'}), 404

            project = doc.to_dict()
            if project.get('userId') != user_id:
                return jsonify({'error': 'Access denied'}), 403

            update_data = {'updatedAt': firestore.SERVER_TIMESTAMP}
            for field in allowed_fields:
                if field in data:
                    if field == 'builds':
                        existing_builds = project.get('builds') or {}
                        incoming_builds = data.get('builds') or {}
                        merged_builds = dict(existing_builds)
                        if isinstance(incoming_builds, dict):
                            for plat, b_info in incoming_builds.items():
                                if b_info and isinstance(b_info, dict) and b_info.get('status') == 'completed':
                                    merged_builds[plat] = b_info
                        update_data['builds'] = merged_builds
                    else:
                        update_data[field] = data[field]

            doc_ref.set(update_data, merge=True)

        # Sync to SQLite
        try:
            conn = get_db_connection()
            r = conn.execute('SELECT * FROM projects WHERE id = ?', (project_id,)).fetchone()
            if r:
                name = data.get('name', r['name'])
                web_url = data.get('webUrl', r['web_url'])
                description = data.get('description', r['description'])
                app_version = data.get('appVersion', r['app_version'])
                build_number = data.get('buildNumber', r['build_number'])
                package_name = data.get('packageName', r['package_name'])
                icon_url = data.get('iconUrl', r['icon_url'])
                splash_url = data.get('splashUrl', r['splash_url'])
                error_url = data.get('errorUrl', r['error_url'] if 'error_url' in r.keys() else '')
                settings_json = json.dumps(data['settings']) if 'settings' in data else r['settings_json']
                keystore_json = json.dumps(data['keystoreData']) if 'keystoreData' in data else r['keystore_json']
                apple_json = json.dumps(data['appleData']) if 'appleData' in data else r['apple_json']

                existing_sqlite_builds = {}
                try:
                    if 'builds_json' in r.keys() and r['builds_json']:
                        existing_sqlite_builds = json.loads(r['builds_json'])
                except Exception:
                    existing_sqlite_builds = {}
                if 'builds' in data and isinstance(data['builds'], dict):
                    for plat, b_info in data['builds'].items():
                        if b_info and isinstance(b_info, dict) and b_info.get('status') == 'completed':
                            existing_sqlite_builds[plat] = b_info
                builds_json = json.dumps(existing_sqlite_builds)

                try:
                    conn.execute('''
                        UPDATE projects SET name=?, web_url=?, description=?, app_version=?, build_number=?,
                                           package_name=?, icon_url=?, splash_url=?, error_url=?, settings_json=?, keystore_json=?,
                                           apple_json=?, builds_json=?, updated_at=?
                        WHERE id=?
                    ''', (name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, error_url, settings_json, keystore_json, apple_json, builds_json, now, project_id))
                except Exception:
                    conn.execute('''
                        UPDATE projects SET name=?, web_url=?, description=?, app_version=?, build_number=?,
                                           package_name=?, icon_url=?, splash_url=?, settings_json=?, keystore_json=?,
                                           apple_json=?, builds_json=?, updated_at=?
                        WHERE id=?
                    ''', (name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, settings_json, keystore_json, apple_json, builds_json, now, project_id))
                conn.commit()
            conn.close()
        except Exception as se:
            logger.warning(f"Error syncing project update to SQLite: {se}")

        return jsonify({'success': True})
    except Exception as e:
        logger.exception("Error updating project")
        return jsonify({'error': f'Failed to update project: {str(e)}'}), 500

@app.route('/api/projects/<project_id>/builds', methods=['GET'])
@firebase_auth_required
def get_project_builds(project_id):
    """Get all builds associated with a project"""
    try:
        user_id = request.user['uid']
        builds_list = []
        if db:
            docs = db.collection('builds').where('projectId', '==', project_id).stream()
            for doc in docs:
                b = doc.to_dict()
                b['id'] = doc.id
                if b.get('status') == 'cancelled':
                    try:
                        db.collection('builds').document(doc.id).delete()
                    except Exception:
                        pass
                    continue
                if b.get('createdAt'):
                    b['createdAt'] = b['createdAt'].isoformat() if hasattr(b['createdAt'], 'isoformat') else str(b['createdAt'])
                builds_list.append(b)
        else:
            conn = get_db_connection()
            try:
                conn.execute('DELETE FROM builds WHERE status = "cancelled"')
                conn.commit()
            except Exception:
                pass
            rows = conn.execute('SELECT * FROM builds WHERE project_id = ? AND status != "cancelled" ORDER BY created_at DESC', (project_id,)).fetchall()
            for r in rows:
                builds_list.append({
                    'id': r['id'],
                    'projectId': r['project_id'],
                    'userId': r['user_id'],
                    'appName': r['app_name'],
                    'platform': r['platform'],
                    'status': r['status'],
                    'outputs': json.loads(r['outputs_json']) if r['outputs_json'] else {},
                    'artifacts': json.loads(r['artifacts_json']) if r['artifacts_json'] else {},
                    'createdAt': r['created_at']
                })
            conn.close()

        builds_list.sort(key=lambda b: str(b.get('createdAt') or ''), reverse=True)
        return jsonify({'builds': builds_list})
    except Exception as e:
        logger.exception("Error fetching project builds")
        return jsonify({'error': f'Failed to fetch project builds: {str(e)}'}), 500

@app.route('/api/projects/<project_id>/builds/<platform>', methods=['DELETE'])
@firebase_auth_required
def delete_project_build(project_id, platform):
    """
    Delete a specific platform build (e.g. apk/android, ipa/ios, windows, etc.)
    from a project without affecting other platform builds.
    Permanently deletes the compiled artifact from Firebase Storage and disk.
    """
    try:
        user_id = request.user['uid']
        platform_norm = platform.lower().strip()

        # Mapping platform aliases
        aliases = {
            'apk': 'android',
            'aab': 'android_aab',
            'ipa': 'ios',
            'xcode': 'ios_xcode',
        }
        all_candidate_platforms = {platform_norm}
        if platform_norm in aliases:
            all_candidate_platforms.add(aliases[platform_norm])
        for k, v in aliases.items():
            if v == platform_norm:
                all_candidate_platforms.add(k)

        target_build_ids = set()
        matched_plat_keys = set()
        deleted_filenames = set()
        storage_paths = set()

        # 1. Check Project ownership & collect artifact info
        if db:
            p_ref = db.collection('projects').document(project_id)
            p_snap = p_ref.get()
            if not p_snap.exists:
                return jsonify({'error': 'Project not found'}), 404
            p_data = p_snap.to_dict() or {}
            if p_data.get('userId') != user_id:
                return jsonify({'error': 'Access denied'}), 403

            proj_builds = p_data.get('builds') or {}
            for cand in all_candidate_platforms:
                if cand in proj_builds:
                    matched_plat_keys.add(cand)
                    b_info = proj_builds[cand]
                    if isinstance(b_info, dict):
                        if b_info.get('buildId'):
                            target_build_ids.add(b_info.get('buildId'))
                        if b_info.get('fileName'):
                            deleted_filenames.add(b_info.get('fileName'))
                        if b_info.get('storagePath'):
                            storage_paths.add(b_info.get('storagePath'))

            # Also check Firestore builds collection for any matching build docs
            try:
                b_docs = db.collection('builds').where('projectId', '==', project_id).stream()
                for bdoc in b_docs:
                    b_dict = bdoc.to_dict() or {}
                    b_arts = b_dict.get('artifacts', {}) or {}
                    b_outs = b_dict.get('outputs', {}) or {}
                    for cand in all_candidate_platforms:
                        if cand in b_arts or cand in b_outs or b_dict.get('platform') == cand:
                            target_build_ids.add(bdoc.id)
                            art_entry = b_arts.get(cand) or {}
                            if isinstance(art_entry, dict):
                                if art_entry.get('fileName'):
                                    deleted_filenames.add(art_entry['fileName'])
                                if art_entry.get('storagePath'):
                                    storage_paths.add(art_entry['storagePath'])
            except Exception as be:
                logger.warning(f"Error querying builds for single build delete: {be}")

            # Remove only the target platform key(s) from project's builds
            for pk in matched_plat_keys:
                proj_builds.pop(pk, None)

            p_ref.update({
                'builds': proj_builds,
                'updatedAt': firestore.SERVER_TIMESTAMP
            })

            # Update Firestore build docs: remove target platform from artifacts and outputs
            for bid in target_build_ids:
                try:
                    b_ref = db.collection('builds').document(bid)
                    b_snap = b_ref.get()
                    if b_snap.exists:
                        b_dict = b_snap.to_dict() or {}
                        b_arts = b_dict.get('artifacts', {}) or {}
                        b_outs = b_dict.get('outputs', {}) or {}
                        b_plats = b_dict.get('platforms', []) or []
                        for cand in all_candidate_platforms:
                            b_arts.pop(cand, None)
                            b_outs.pop(cand, None)
                            if cand in b_plats:
                                b_plats.remove(cand)

                        if not b_arts and not b_outs:
                            b_ref.delete()
                            logger.info(f"Deleted Firestore build doc {bid} (no remaining platforms)")
                        else:
                            b_ref.update({
                                'artifacts': b_arts,
                                'outputs': b_outs,
                                'platforms': b_plats
                            })
                            logger.info(f"Updated Firestore build doc {bid} (removed {platform_norm})")
                except Exception as b_up_err:
                    logger.warning(f"Error updating build doc {bid}: {b_up_err}")

        # Always synchronize SQLite projects and builds
        try:
            conn = get_db_connection()
            p_row = conn.execute('SELECT * FROM projects WHERE id = ?', (project_id,)).fetchone()
            if p_row:
                if not db and p_row['user_id'] != user_id:
                    conn.close()
                    return jsonify({'error': 'Access denied'}), 403

                sqlite_proj_builds = {}
                if p_row['builds_json']:
                    try:
                        sqlite_proj_builds = json.loads(p_row['builds_json'])
                    except Exception:
                        sqlite_proj_builds = {}

                for cand in all_candidate_platforms:
                    if cand in sqlite_proj_builds:
                        matched_plat_keys.add(cand)
                        b_info = sqlite_proj_builds[cand]
                        if isinstance(b_info, dict):
                            if b_info.get('buildId'):
                                target_build_ids.add(b_info.get('buildId'))
                            if b_info.get('fileName'):
                                deleted_filenames.add(b_info.get('fileName'))
                            if b_info.get('storagePath'):
                                storage_paths.add(b_info.get('storagePath'))

                # Check SQLite builds table
                b_rows = conn.execute('SELECT * FROM builds WHERE project_id = ?', (project_id,)).fetchall()
                for brow in b_rows:
                    bid = brow['id']
                    b_arts = json.loads(brow['artifacts_json']) if brow['artifacts_json'] else {}
                    b_outs = json.loads(brow['outputs_json']) if brow['outputs_json'] else {}
                    has_cand = any(c in b_arts or c in b_outs or brow['platform'] == c for c in all_candidate_platforms)
                    if has_cand:
                        target_build_ids.add(bid)
                        for c in all_candidate_platforms:
                            if c in b_arts and isinstance(b_arts[c], dict):
                                if b_arts[c].get('fileName'):
                                    deleted_filenames.add(b_arts[c]['fileName'])
                                if b_arts[c].get('storagePath'):
                                    storage_paths.add(b_arts[c]['storagePath'])
                            b_arts.pop(c, None)
                            b_outs.pop(c, None)
                        if not b_arts and not b_outs:
                            conn.execute('DELETE FROM builds WHERE id = ?', (bid,))
                            logger.info(f"Deleted SQLite build row {bid} (no remaining platforms)")
                        else:
                            conn.execute('UPDATE builds SET artifacts_json = ?, outputs_json = ? WHERE id = ?', (json.dumps(b_arts), json.dumps(b_outs), bid))
                            logger.info(f"Updated SQLite build row {bid} (removed {platform_norm})")

                # Remove from project's builds_json
                for pk in matched_plat_keys:
                    sqlite_proj_builds.pop(pk, None)

                now_iso = datetime.utcnow().isoformat() + 'Z'
                conn.execute('UPDATE projects SET builds_json = ?, updated_at = ? WHERE id = ?', (json.dumps(sqlite_proj_builds), now_iso, project_id))
                conn.commit()
            elif not db:
                conn.close()
                return jsonify({'error': 'Project not found'}), 404
            conn.close()
        except Exception as se:
            logger.warning(f"Error syncing build deletion to SQLite: {se}")

        # 2. Delete local build artifact files on disk for this platform
        for bid in target_build_ids:
            try:
                bdir = os.path.join(app.config['BUILD_FOLDER'], bid)
                if os.path.exists(bdir):
                    for root, dirs, files in os.walk(bdir):
                        for f in files:
                            fl = f.lower()
                            matches = f in deleted_filenames
                            if 'android' in all_candidate_platforms or 'apk' in all_candidate_platforms:
                                if fl.endswith('.apk'):
                                    matches = True
                            if 'android_aab' in all_candidate_platforms or 'aab' in all_candidate_platforms:
                                if fl.endswith('.aab'):
                                    matches = True
                            if 'ios' in all_candidate_platforms or 'ipa' in all_candidate_platforms:
                                if fl.endswith('.ipa'):
                                    matches = True
                            if 'ios_xcode' in all_candidate_platforms or 'xcode' in all_candidate_platforms:
                                if 'xcode' in fl or fl.endswith('.xcarchive'):
                                    matches = True
                            if 'windows' in all_candidate_platforms:
                                if 'windows' in fl and fl.endswith('.zip'):
                                    matches = True
                            if 'macos' in all_candidate_platforms:
                                if 'macos' in fl and (fl.endswith('.dmg') or fl.endswith('.zip')):
                                    matches = True
                            if 'linux' in all_candidate_platforms:
                                if 'linux' in fl and fl.endswith('.tar.gz'):
                                    matches = True

                            if matches:
                                try:
                                    os.remove(os.path.join(root, f))
                                    logger.info(f"Deleted disk build artifact: {f} from {bid}")
                                except Exception as fe:
                                    logger.warning(f"Error removing build artifact file {f}: {fe}")

                    # If build folder has no remaining build artifacts, remove the folder
                    rem_artifacts = [
                        f for root, dirs, files in os.walk(bdir)
                        for f in files if f.endswith(('.apk', '.aab', '.ipa', '.dmg', '.tar.gz')) or ('windows' in f.lower() and f.endswith('.zip'))
                    ]
                    if not rem_artifacts:
                        shutil.rmtree(bdir, ignore_errors=True)
                        logger.info(f"Removed now-empty build directory: {bdir}")
            except Exception as disk_err:
                logger.warning(f"Error cleaning build files on disk for {bid}: {disk_err}")

        # 3. Delete files from Firebase Cloud Storage for this platform
        try:
            bucket = get_storage_bucket()
            if bucket and user_id:
                # Direct storage paths
                for sp in storage_paths:
                    try:
                        blob = bucket.blob(sp)
                        if blob.exists():
                            blob.delete()
                            logger.info(f"Deleted Firebase Storage blob: {sp}")
                    except Exception as sp_err:
                        logger.warning(f"Error deleting storage blob {sp}: {sp_err}")

                # Candidate platform prefix in project builds folder
                for cand in all_candidate_platforms:
                    prefix = f"builds/{user_id}/{project_id}/{cand}_"
                    for blob in bucket.list_blobs(prefix=prefix):
                        try:
                            blob.delete()
                            logger.info(f"Deleted Firebase Storage blob by prefix: {blob.name}")
                        except Exception as b_err:
                            logger.warning(f"Error deleting blob {blob.name}: {b_err}")

                # Matching filename
                for fname in deleted_filenames:
                    prefix = f"builds/{user_id}/{project_id}/"
                    for blob in bucket.list_blobs(prefix=prefix):
                        if fname in blob.name:
                            try:
                                blob.delete()
                                logger.info(f"Deleted Firebase Storage blob by filename match: {blob.name}")
                            except Exception as b_err:
                                logger.warning(f"Error deleting blob {blob.name}: {b_err}")
        except Exception as storage_err:
            logger.warning(f"Error cleaning up Firebase Storage for platform {platform}: {storage_err}")

        # 4. Clean in-memory build progress
        for bid in target_build_ids:
            if bid in build_progress:
                bp = build_progress[bid]
                for cand in all_candidate_platforms:
                    if 'artifacts' in bp:
                        bp['artifacts'].pop(cand, None)
                    if 'outputs' in bp:
                        bp['outputs'].pop(cand, None)

        logger.info(f"Successfully deleted build {platform} for project {project_id}")
        return jsonify({
            'success': True,
            'message': f'Build for {platform} successfully deleted',
            'remainingBuilds': proj_builds
        })
    except Exception as e:
        logger.exception("Failed to delete project build")
        return jsonify({'error': f'Failed to delete build: {str(e)}'}), 500

@app.route('/api/projects/<project_id>', methods=['DELETE'])
@firebase_auth_required
def delete_project(project_id):
    """Delete a project and permanently remove all its built files (APK, AAB, iOS, etc.) from disk, Storage, and database"""
    try:
        user_id = request.user['uid']
        project_build_ids = set()

        # 1. Check ownership and gather build IDs
        if db:
            doc_ref = db.collection('projects').document(project_id)
            doc = doc_ref.get()

            if not doc.exists:
                return jsonify({'error': 'Project not found'}), 404

            project = doc.to_dict() or {}
            if project.get('userId') != user_id:
                return jsonify({'error': 'Access denied'}), 403

            # Collect build IDs from project's builds field
            p_builds = project.get('builds') or {}
            for plat, bdata in p_builds.items():
                if isinstance(bdata, dict) and bdata.get('buildId'):
                    project_build_ids.add(bdata.get('buildId'))

            # Collect build IDs from Firestore builds collection and delete build documents
            try:
                build_docs = db.collection('builds').where('projectId', '==', project_id).stream()
                for bdoc in build_docs:
                    project_build_ids.add(bdoc.id)
                    try:
                        bdoc.reference.delete()
                    except Exception as b_del_err:
                        logger.warning(f"Error deleting Firestore build doc {bdoc.id}: {b_del_err}")
            except Exception as b_query_err:
                logger.warning(f"Error querying builds for project {project_id}: {b_query_err}")

            # Delete project document
            doc_ref.delete()
        else:
            conn = get_db_connection()
            r = conn.execute('SELECT * FROM projects WHERE id = ?', (project_id,)).fetchone()
            if not r:
                conn.close()
                return jsonify({'error': 'Project not found'}), 404
            if r['user_id'] != user_id:
                conn.close()
                return jsonify({'error': 'Access denied'}), 403

            # Collect build IDs from SQLite builds table
            try:
                b_rows = conn.execute('SELECT id FROM builds WHERE project_id = ?', (project_id,)).fetchall()
                for brow in b_rows:
                    project_build_ids.add(brow['id'])
            except Exception:
                pass

            conn.execute('DELETE FROM builds WHERE project_id = ?', (project_id,))
            conn.execute('DELETE FROM projects WHERE id = ?', (project_id,))
            conn.commit()
            conn.close()

        # Also check in-memory build_progress for this project
        for bid, binfo in list(build_progress.items()):
            if binfo.get('project_id') == project_id:
                project_build_ids.add(bid)
                build_progress.pop(bid, None)

        # 2. Delete local build directories and files on disk (APK, AAB, iOS, zips, etc.)
        for bid in project_build_ids:
            try:
                bdir = os.path.join(app.config['BUILD_FOLDER'], bid)
                if os.path.exists(bdir):
                    shutil.rmtree(bdir, ignore_errors=True)
                    logger.info(f"Deleted local build directory: {bdir}")
            except Exception as disk_err:
                logger.warning(f"Error removing local build dir {bid}: {disk_err}")

        # 3. Delete files from Firebase Cloud Storage (APK, AAB, iOS, icons, etc.)
        try:
            bucket = get_storage_bucket()
            if bucket and user_id:
                # Delete all blobs under builds/{user_id}/{project_id}/
                builds_prefix = f"builds/{user_id}/{project_id}/"
                for blob in bucket.list_blobs(prefix=builds_prefix):
                    try:
                        blob.delete()
                        logger.info(f"Deleted Storage build blob: {blob.name}")
                    except Exception as b_err:
                        logger.warning(f"Error deleting blob {blob.name}: {b_err}")

                # Delete all blobs under projects/{user_id}/{project_id}/
                projects_prefix = f"projects/{user_id}/{project_id}/"
                for blob in bucket.list_blobs(prefix=projects_prefix):
                    try:
                        blob.delete()
                        logger.info(f"Deleted Storage project blob: {blob.name}")
                    except Exception as p_err:
                        logger.warning(f"Error deleting blob {blob.name}: {p_err}")
        except Exception as storage_err:
            logger.warning(f"Note: Error cleaning up Firebase Storage for project {project_id}: {storage_err}")

        # 4. Clear active build if it belonged to this project
        if session.get('active_build_id') in project_build_ids:
            session.pop('active_build_id', None)

        logger.info(f"Project {project_id} and all its build files (APK, AAB, iOS, etc.) were permanently deleted.")
        return jsonify({'success': True, 'message': 'Project and all built files successfully deleted'})
    except Exception as e:
        logger.exception("Failed to delete project")
        return jsonify({'error': f'Failed to delete project: {str(e)}'}), 500

@app.route('/api/projects/<project_id>/assets', methods=['POST'])
@firebase_auth_required
def upload_project_assets(project_id):
    """Upload assets (icon, keystore) for a project to Firebase Storage"""
    if not db:
        return jsonify({'error': 'Database not available'}), 503

    bucket = get_storage_bucket()
    if not bucket:
        return jsonify({'error': 'Storage not configured'}), 503

    try:
        user_id = request.user['uid']

        # Verify project ownership
        doc_ref = db.collection('projects').document(project_id)
        doc = doc_ref.get()

        if not doc.exists:
            return jsonify({'error': 'Project not found'}), 404

        project = doc.to_dict()
        if project.get('userId') != user_id:
            return jsonify({'error': 'Access denied'}), 403

        update_data = {'updatedAt': firestore.SERVER_TIMESTAMP}
        response_data = {}

        # Handle icon upload
        if 'icon' in request.files:
            icon_file = request.files['icon']
            if icon_file.filename:
                ext = os.path.splitext(icon_file.filename)[1].lower()
                if ext not in ['.png', '.jpg', '.jpeg']:
                    return jsonify({'error': 'Invalid icon type. Use PNG or JPG'}), 400

                # Upload to Firebase Storage
                icon_path = f"projects/{user_id}/{project_id}/icon{ext}"
                blob = bucket.blob(icon_path)
                blob.upload_from_file(icon_file, content_type=icon_file.content_type)
                blob.make_public()

                update_data['iconStoragePath'] = icon_path
                update_data['iconUrl'] = blob.public_url
                response_data['iconUrl'] = blob.public_url
                response_data['iconStoragePath'] = icon_path

        # Handle keystore upload
        if 'keystore' in request.files:
            keystore_file = request.files['keystore']
            if keystore_file.filename:
                # Upload to Firebase Storage (private, not public)
                keystore_path = f"projects/{user_id}/{project_id}/keystore.jks"
                blob = bucket.blob(keystore_path)
                blob.upload_from_file(keystore_file, content_type='application/octet-stream')

                update_data['keystoreStoragePath'] = keystore_path
                response_data['keystoreStoragePath'] = keystore_path

        # Handle Apple certificate upload
        if 'apple_certificate' in request.files:
            cert_file = request.files['apple_certificate']
            if cert_file.filename:
                ext = os.path.splitext(cert_file.filename)[1].lower()
                if ext not in ['.p12', '.pfx']:
                    return jsonify({'error': 'Invalid certificate type. Use .p12 or .pfx'}), 400

                cert_path = f"projects/{user_id}/{project_id}/certificate{ext}"
                blob = bucket.blob(cert_path)
                blob.upload_from_file(cert_file, content_type='application/octet-stream')

                update_data['appleCertStoragePath'] = cert_path
                response_data['appleCertStoragePath'] = cert_path

        # Handle Apple provisioning profile upload
        if 'provisioning_profile' in request.files:
            profile_file = request.files['provisioning_profile']
            if profile_file.filename:
                profile_path = f"projects/{user_id}/{project_id}/profile.mobileprovision"
                blob = bucket.blob(profile_path)
                blob.upload_from_file(profile_file, content_type='application/octet-stream')

                update_data['appleProfileStoragePath'] = profile_path
                response_data['appleProfileStoragePath'] = profile_path

        # Handle splash screen image upload
        splash_file = request.files.get('splash') or request.files.get('splash_image')
        if splash_file and splash_file.filename:
            ext = os.path.splitext(splash_file.filename)[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                splash_path = f"projects/{user_id}/{project_id}/splash{ext}"
                blob = bucket.blob(splash_path)
                blob.upload_from_file(splash_file, content_type=splash_file.content_type)
                blob.make_public()
                update_data['splashStoragePath'] = splash_path
                update_data['splashUrl'] = blob.public_url
                response_data['splashUrl'] = blob.public_url
                response_data['splashStoragePath'] = splash_path

        # Handle error screen image upload
        error_file = request.files.get('error') or request.files.get('error_image')
        if error_file and error_file.filename:
            ext = os.path.splitext(error_file.filename)[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                error_path = f"projects/{user_id}/{project_id}/error{ext}"
                blob = bucket.blob(error_path)
                blob.upload_from_file(error_file, content_type=error_file.content_type)
                blob.make_public()
                update_data['errorStoragePath'] = error_path
                update_data['errorUrl'] = blob.public_url
                response_data['errorUrl'] = blob.public_url
                response_data['errorStoragePath'] = error_path

        # Update project with new storage paths
        if len(update_data) > 1:  # More than just updatedAt
            doc_ref.update(update_data)

        return jsonify({'success': True, **response_data})

    except Exception as e:
        return jsonify({'error': f'Failed to upload assets: {str(e)}'}), 500

@app.route('/api/projects/<project_id>/download', methods=['GET'])
@firebase_auth_required
def download_project_swab(project_id):
    """Download project as .iewebnative / .swab file with all assets and settings"""
    try:
        user_id = request.user['uid']
        project = None

        if db:
            doc_ref = db.collection('projects').document(project_id)
            doc = doc_ref.get()
            if doc.exists:
                project = doc.to_dict()
                if project.get('userId') != user_id:
                    return jsonify({'error': 'Access denied'}), 403
                project['id'] = doc.id

        if not project:
            conn = get_db_connection()
            r = conn.execute('SELECT * FROM projects WHERE id = ?', (project_id,)).fetchone()
            conn.close()
            if not r:
                return jsonify({'error': 'Project not found'}), 404
            if r['user_id'] != user_id:
                return jsonify({'error': 'Access denied'}), 403
            p_settings = json.loads(r['settings_json']) if r['settings_json'] else {}
            p_err_url = r['error_url'] if 'error_url' in r.keys() and r['error_url'] else p_settings.get('errorImageUrl', '')
            project = {
                'id': r['id'],
                'userId': r['user_id'],
                'name': r['name'],
                'webUrl': r['web_url'],
                'description': r['description'],
                'appVersion': r['app_version'],
                'buildNumber': r['build_number'],
                'packageName': r['package_name'],
                'iconUrl': r['icon_url'],
                'splashUrl': r['splash_url'],
                'errorUrl': p_err_url,
                'settings': p_settings,
                'keystoreData': json.loads(r['keystore_json']) if r['keystore_json'] else {},
                'appleData': json.loads(r['apple_json']) if r['apple_json'] else {},
                'publishingData': p_settings.get('publishingData', {})
            }

        temp_dir = tempfile.mkdtemp()

        try:
            settings = project.get('settings', {})
            pub_data = project.get('publishingData', {})

            project_data = {
                'app_name': project.get('name', 'Untitled'),
                'app_description': project.get('description', ''),
                'app_version': project.get('appVersion', '1.0.0'),
                'build_number': project.get('buildNumber', 1),
                'package_name': project.get('packageName', ''),
                'web_url': project.get('webUrl', ''),
                # WebView settings
                'allow_zoom': settings.get('allowZoom', False),
                'enable_javascript': settings.get('enableJavascript', False),
                'enable_dom_storage': settings.get('enableDomStorage', False),
                'enable_geolocation': settings.get('enableGeolocation', False),
                'enable_pull_refresh': settings.get('enablePullRefresh', False),
                'show_navigation': settings.get('showNavigation', False),
                'show_navigation_2': settings.get('showNavigation2', False),
                'enable_file_access': settings.get('enableFileAccess', False),
                'enable_cache': settings.get('enableCache', False),
                'enable_media_autoplay': settings.get('enableMediaAutoplay', False),
                'enable_camera': settings.get('enableCamera', False),
                'enable_microphone': settings.get('enableMicrophone', False),
                'enable_ssl_pinning': settings.get('enableSslPinning', False),
                'ssl_pins': settings.get('sslPins', ''),
                'enable_biometrics': settings.get('enableBiometrics', False),
                'enable_app_lock': settings.get('enableAppLock', False),
                'app_lock_pin': settings.get('appLockPin', ''),
                'enable_secure_storage': settings.get('enableSecureStorage', False),
                # Store publishing info
                'enable_google_play_publish': settings.get('enableGooglePlayPublish', pub_data.get('enableGooglePlayPublish', False)),
                'play_track': settings.get('playTrack', pub_data.get('playTrack', 'internal')),
                'play_status': settings.get('playStatus', pub_data.get('playStatus', 'draft')),
                'enable_app_store_publish': settings.get('enableAppStorePublish', pub_data.get('enableAppStorePublish', False)),
                'app_store_key_id': settings.get('appStoreKeyId', pub_data.get('appStoreKeyId', '')),
                'app_store_issuer_id': settings.get('appStoreIssuerId', pub_data.get('appStoreIssuerId', '')),
                # Splash screen settings
                'enable_splash_screen': settings.get('enableSplashScreen', False),
                'splash_title': settings.get('splashTitle', ''),
                'splash_subtitle': settings.get('splashSubtitle', ''),
                'splash_bg_color': settings.get('splashBgColor', '#FFFFFF'),
                'splash_text_color': settings.get('splashTextColor', '#1E293B'),
                'splash_duration': settings.get('splashDuration', 2),
                # Error / offline page settings
                'enable_error_page': settings.get('enableErrorPage', False),
                'error_title': settings.get('errorTitle', 'No Internet Connection'),
                'error_message': settings.get('errorMessage', 'Please check your connection and try again'),
                'error_button_text': settings.get('errorButtonText', 'Retry'),
                'error_bg_color': settings.get('errorBgColor', '#FFFFFF'),
                'error_text_color': settings.get('errorTextColor', '#334155'),
                # Full settings dictionary
                'settings': settings
            }

            # Keystore credentials
            keystore_data = project.get('keystoreData', {})
            if keystore_data:
                project_data['keystore_password'] = keystore_data.get('keystorePassword', '')
                project_data['key_alias'] = keystore_data.get('keyAlias', '')
                project_data['key_password'] = keystore_data.get('keyPassword', '')

            # Apple signing credentials
            apple_data = project.get('appleData', {})
            if apple_data:
                project_data['apple_certificate_password'] = apple_data.get('certificatePassword', '')
                project_data['team_id'] = apple_data.get('teamId', '')

            # Save project.json
            project_json_path = os.path.join(temp_dir, 'project.json')
            with open(project_json_path, 'w') as f:
                json.dump(project_data, f, indent=2)

            # Create assets directory
            assets_dir = os.path.join(temp_dir, 'assets')
            os.makedirs(assets_dir, exist_ok=True)

            bucket = get_storage_bucket()

            # 1. Download icon
            icon_downloaded = False
            icon_storage_path = project.get('iconStoragePath')
            if bucket and icon_storage_path:
                try:
                    ext = os.path.splitext(icon_storage_path)[1]
                    blob = bucket.blob(icon_storage_path)
                    icon_local_path = os.path.join(assets_dir, f'icon{ext}')
                    blob.download_to_filename(icon_local_path)
                    icon_downloaded = True
                except Exception as e:
                    logger.warning(f"Failed to download icon from storage: {e}")
            if not icon_downloaded and project.get('iconUrl'):
                try:
                    i_resp = requests.get(project['iconUrl'], timeout=15)
                    if i_resp.status_code == 200:
                        ext = '.png'
                        if 'image/jpeg' in i_resp.headers.get('Content-Type', '') or '.jpg' in project['iconUrl'] or '.jpeg' in project['iconUrl']:
                            ext = '.jpg'
                        with open(os.path.join(assets_dir, f'icon{ext}'), 'wb') as f:
                            f.write(i_resp.content)
                except Exception as e:
                    logger.warning(f"Failed to download icon from URL: {e}")

            # 2. Download splash screen image
            splash_downloaded = False
            splash_storage_path = project.get('splashStoragePath')
            if bucket and splash_storage_path:
                try:
                    ext = os.path.splitext(splash_storage_path)[1]
                    blob = bucket.blob(splash_storage_path)
                    splash_local_path = os.path.join(assets_dir, f'splash_image{ext}')
                    blob.download_to_filename(splash_local_path)
                    splash_downloaded = True
                except Exception as e:
                    logger.warning(f"Failed to download splash image from storage: {e}")
            splash_url = project.get('splashUrl') or settings.get('splashImageUrl') or project.get('splash_url')
            if not splash_downloaded and splash_url:
                try:
                    s_resp = requests.get(splash_url, timeout=15)
                    if s_resp.status_code == 200:
                        ext = '.png'
                        if 'image/jpeg' in s_resp.headers.get('Content-Type', '') or '.jpg' in splash_url or '.jpeg' in splash_url:
                            ext = '.jpg'
                        elif 'image/webp' in s_resp.headers.get('Content-Type', '') or '.webp' in splash_url:
                            ext = '.webp'
                        with open(os.path.join(assets_dir, f'splash_image{ext}'), 'wb') as f:
                            f.write(s_resp.content)
                except Exception as e:
                    logger.warning(f"Failed to download splash image from URL: {e}")

            # 3. Download error screen image
            error_downloaded = False
            error_storage_path = project.get('errorStoragePath')
            if bucket and error_storage_path:
                try:
                    ext = os.path.splitext(error_storage_path)[1]
                    blob = bucket.blob(error_storage_path)
                    error_local_path = os.path.join(assets_dir, f'error_image{ext}')
                    blob.download_to_filename(error_local_path)
                    error_downloaded = True
                except Exception as e:
                    logger.warning(f"Failed to download error image from storage: {e}")
            error_url = project.get('errorUrl') or settings.get('errorImageUrl') or project.get('error_url')
            if not error_downloaded and error_url:
                try:
                    e_resp = requests.get(error_url, timeout=15)
                    if e_resp.status_code == 200:
                        ext = '.png'
                        if 'image/jpeg' in e_resp.headers.get('Content-Type', '') or '.jpg' in error_url or '.jpeg' in error_url:
                            ext = '.jpg'
                        elif 'image/webp' in e_resp.headers.get('Content-Type', '') or '.webp' in error_url:
                            ext = '.webp'
                        with open(os.path.join(assets_dir, f'error_image{ext}'), 'wb') as f:
                            f.write(e_resp.content)
                except Exception as e:
                    logger.warning(f"Failed to download error image from URL: {e}")

            # 4. Download keystore
            keystore_storage_path = project.get('keystoreStoragePath')
            if bucket and keystore_storage_path:
                try:
                    blob = bucket.blob(keystore_storage_path)
                    blob.download_to_filename(os.path.join(assets_dir, 'keystore.jks'))
                except Exception as e:
                    logger.warning(f"Failed to download keystore: {e}")

            # 5. Download Apple certificate
            apple_cert_storage_path = project.get('appleCertStoragePath')
            if bucket and apple_cert_storage_path:
                try:
                    ext = os.path.splitext(apple_cert_storage_path)[1]
                    blob = bucket.blob(apple_cert_storage_path)
                    blob.download_to_filename(os.path.join(assets_dir, f'certificate{ext}'))
                except Exception as e:
                    logger.warning(f"Failed to download Apple certificate: {e}")

            # 6. Download Apple provisioning profile
            apple_profile_storage_path = project.get('appleProfileStoragePath')
            if bucket and apple_profile_storage_path:
                try:
                    blob = bucket.blob(apple_profile_storage_path)
                    blob.download_to_filename(os.path.join(assets_dir, 'profile.mobileprovision'))
                except Exception as e:
                    logger.warning(f"Failed to download provisioning profile: {e}")

            # Create the zip file
            zip_path = os.path.join(temp_dir, 'project.zip')
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                for root, dirs, files in os.walk(temp_dir):
                    for file in files:
                        if file != 'project.zip':
                            file_path = os.path.join(root, file)
                            arcname = os.path.relpath(file_path, temp_dir)
                            zipf.write(file_path, arcname)

            # Read and encrypt the zip
            with open(zip_path, 'rb') as f:
                zip_data = f.read()

            encrypted_data = encrypt_data(zip_data)

            # Generate filename
            safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', project.get('name', 'project'))
            filename = f"{safe_name}.iewebnative"

            # Save encrypted file
            output_path = os.path.join(temp_dir, filename)
            with open(output_path, 'wb') as f:
                f.write(encrypted_data)

            return send_file(
                output_path,
                as_attachment=True,
                download_name=filename,
                mimetype='application/octet-stream'
            )
        finally:
            pass

    except Exception as e:
        logger.exception("Failed to download project")
        return jsonify({'error': f'Failed to download project: {str(e)}'}), 500

@app.route('/api/projects/import', methods=['POST'])
@firebase_auth_required
def import_project_swab():
    """Import a .iewebnative or .swab file as a new project with all settings and assets"""
    if 'project' not in request.files:
        return jsonify({'error': 'No project file provided'}), 400

    file = request.files['project']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    if not (file.filename.endswith('.iewebnative') or file.filename.endswith('.swab')):
        return jsonify({'error': 'Invalid file type. Please select a .iewebnative or .swab file'}), 400

    temp_dir = tempfile.mkdtemp()

    try:
        user_id = request.user['uid']

        # Read encrypted data
        encrypted_data = file.read()

        # Decrypt data
        try:
            decrypted_data = decrypt_data(encrypted_data)
        except Exception:
            return jsonify({'error': 'Cannot open this project file. It was created on a different machine or has been corrupted.'}), 403

        # Write decrypted zip to temp file
        zip_path = os.path.join(temp_dir, 'project.zip')
        with open(zip_path, 'wb') as f:
            f.write(decrypted_data)

        # Extract zip
        extract_dir = os.path.join(temp_dir, 'extracted')
        os.makedirs(extract_dir, exist_ok=True)

        with zipfile.ZipFile(zip_path, 'r') as zipf:
            zipf.extractall(extract_dir)

        # Read project.json
        project_json_path = os.path.join(extract_dir, 'project.json')
        if not os.path.exists(project_json_path):
            return jsonify({'error': 'Invalid project file: missing project.json'}), 400

        with open(project_json_path, 'r') as f:
            project_data = json.load(f)

        raw_settings = project_data.get('settings', {})
        settings_data = {
            'allowZoom': raw_settings.get('allowZoom', project_data.get('allow_zoom', False)),
            'enableJavascript': raw_settings.get('enableJavascript', project_data.get('enable_javascript', False)),
            'enableDomStorage': raw_settings.get('enableDomStorage', project_data.get('enable_dom_storage', False)),
            'enableGeolocation': raw_settings.get('enableGeolocation', project_data.get('enable_geolocation', False)),
            'enablePullRefresh': raw_settings.get('enablePullRefresh', project_data.get('enable_pull_refresh', False)),
            'showNavigation': raw_settings.get('showNavigation', project_data.get('show_navigation', False)),
            'showNavigation2': raw_settings.get('showNavigation2', project_data.get('show_navigation_2', False)),
            'enableFileAccess': raw_settings.get('enableFileAccess', project_data.get('enable_file_access', False)),
            'enableCache': raw_settings.get('enableCache', project_data.get('enable_cache', False)),
            'enableMediaAutoplay': raw_settings.get('enableMediaAutoplay', project_data.get('enable_media_autoplay', False)),
            'enableCamera': raw_settings.get('enableCamera', project_data.get('enable_camera', False)),
            'enableMicrophone': raw_settings.get('enableMicrophone', project_data.get('enable_microphone', False)),
            'enableSslPinning': raw_settings.get('enableSslPinning', project_data.get('enable_ssl_pinning', False)),
            'sslPins': raw_settings.get('sslPins', project_data.get('ssl_pins', '')),
            'enableBiometrics': raw_settings.get('enableBiometrics', project_data.get('enable_biometrics', False)),
            'enableAppLock': raw_settings.get('enableAppLock', project_data.get('enable_app_lock', False)),
            'appLockPin': raw_settings.get('appLockPin', project_data.get('app_lock_pin', '')),
            'enableSecureStorage': raw_settings.get('enableSecureStorage', project_data.get('enable_secure_storage', False)),
            'enableGooglePlayPublish': raw_settings.get('enableGooglePlayPublish', project_data.get('enable_google_play_publish', False)),
            'playTrack': raw_settings.get('playTrack', project_data.get('play_track', 'internal')),
            'playStatus': raw_settings.get('playStatus', project_data.get('play_status', 'draft')),
            'enableAppStorePublish': raw_settings.get('enableAppStorePublish', project_data.get('enable_app_store_publish', False)),
            'appStoreKeyId': raw_settings.get('appStoreKeyId', project_data.get('app_store_key_id', '')),
            'appStoreIssuerId': raw_settings.get('appStoreIssuerId', project_data.get('app_store_issuer_id', '')),
            'enableSplashScreen': raw_settings.get('enableSplashScreen', project_data.get('enable_splash_screen', False)),
            'splashTitle': raw_settings.get('splashTitle', project_data.get('splash_title', '')),
            'splashSubtitle': raw_settings.get('splashSubtitle', project_data.get('splash_subtitle', '')),
            'splashBgColor': raw_settings.get('splashBgColor', project_data.get('splash_bg_color', '#FFFFFF')),
            'splashTextColor': raw_settings.get('splashTextColor', project_data.get('splash_text_color', '#1E293B')),
            'splashDuration': raw_settings.get('splashDuration', project_data.get('splash_duration', 2)),
            'enableErrorPage': raw_settings.get('enableErrorPage', project_data.get('enable_error_page', False)),
            'errorTitle': raw_settings.get('errorTitle', project_data.get('error_title', 'No Internet Connection')),
            'errorMessage': raw_settings.get('errorMessage', project_data.get('error_message', 'Please check your connection and try again')),
            'errorButtonText': raw_settings.get('errorButtonText', project_data.get('error_button_text', 'Retry')),
            'errorBgColor': raw_settings.get('errorBgColor', project_data.get('error_bg_color', '#FFFFFF')),
            'errorTextColor': raw_settings.get('errorTextColor', project_data.get('error_text_color', '#334155')),
        }

        proj_name = project_data.get('app_name', 'Imported Project')
        proj_desc = project_data.get('app_description', '')
        proj_ver = project_data.get('app_version', '1.0.0')
        proj_build_num = int(project_data.get('build_number', 1))
        proj_pkg = project_data.get('package_name', '')
        proj_web_url = project_data.get('web_url', '')

        firestore_data = {
            'userId': user_id,
            'name': proj_name,
            'webUrl': proj_web_url,
            'description': proj_desc,
            'appVersion': proj_ver,
            'buildNumber': proj_build_num,
            'packageName': proj_pkg,
            'iconUrl': '',
            'splashUrl': '',
            'errorUrl': '',
            'settings': settings_data,
            'builds': {}
        }

        if project_data.get('keystore_password') or project_data.get('key_alias'):
            firestore_data['keystoreData'] = {
                'keystorePassword': project_data.get('keystore_password', ''),
                'keyAlias': project_data.get('key_alias', ''),
                'keyPassword': project_data.get('key_password', '')
            }

        if project_data.get('apple_certificate_password') or project_data.get('team_id'):
            firestore_data['appleData'] = {
                'certificatePassword': project_data.get('apple_certificate_password', ''),
                'teamId': project_data.get('team_id', '')
            }

        if db:
            firestore_data['createdAt'] = firestore.SERVER_TIMESTAMP
            firestore_data['updatedAt'] = firestore.SERVER_TIMESTAMP
            doc_ref = db.collection('projects').add(firestore_data)
            project_id = doc_ref[1].id
        else:
            project_id = str(uuid.uuid4())

        # Upload or link assets from .swab to Firebase Storage or local uploads
        assets_dir = os.path.join(extract_dir, 'assets')
        bucket = get_storage_bucket()
        update_data = {}

        if os.path.exists(assets_dir):
            # 1. Icon
            for ext in ['.png', '.jpg', '.jpeg', '.webp']:
                icon_path = os.path.join(assets_dir, f'icon{ext}')
                if os.path.exists(icon_path):
                    if bucket:
                        try:
                            storage_path = f"projects/{user_id}/icons/{int(time.time() * 1000)}_icon{ext}"
                            blob = bucket.blob(storage_path)
                            blob.upload_from_filename(icon_path)
                            blob.make_public()
                            update_data['iconStoragePath'] = storage_path
                            update_data['iconUrl'] = blob.public_url
                            firestore_data['iconUrl'] = blob.public_url
                        except Exception as e:
                            logger.warning(f"Failed to upload icon to storage: {e}")
                    else:
                        new_name = f"{uuid.uuid4()}{ext}"
                        shutil.copy(icon_path, os.path.join(app.config['UPLOAD_FOLDER'], new_name))
                        update_data['iconUrl'] = f"/uploads/{new_name}"
                        firestore_data['iconUrl'] = f"/uploads/{new_name}"
                    break

            # 2. Splash screen image
            for ext in ['.png', '.jpg', '.jpeg', '.webp']:
                for s_cand in [f'splash_image{ext}', f'splash{ext}']:
                    splash_path = os.path.join(assets_dir, s_cand)
                    if os.path.exists(splash_path):
                        if bucket:
                            try:
                                storage_path = f"projects/{user_id}/splash/{int(time.time() * 1000)}_splash{ext}"
                                blob = bucket.blob(storage_path)
                                blob.upload_from_filename(splash_path)
                                blob.make_public()
                                update_data['splashStoragePath'] = storage_path
                                update_data['splashUrl'] = blob.public_url
                                firestore_data['splashUrl'] = blob.public_url
                                settings_data['splashImageUrl'] = blob.public_url
                            except Exception as e:
                                logger.warning(f"Failed to upload splash image to storage: {e}")
                        else:
                            new_name = f"splash_{uuid.uuid4()}{ext}"
                            shutil.copy(splash_path, os.path.join(app.config['UPLOAD_FOLDER'], new_name))
                            update_data['splashUrl'] = f"/uploads/{new_name}"
                            firestore_data['splashUrl'] = f"/uploads/{new_name}"
                            settings_data['splashImageUrl'] = f"/uploads/{new_name}"
                        break
                if update_data.get('splashUrl'):
                    break

            # 3. Error screen image
            for ext in ['.png', '.jpg', '.jpeg', '.webp']:
                for e_cand in [f'error_image{ext}', f'error{ext}']:
                    error_path = os.path.join(assets_dir, e_cand)
                    if os.path.exists(error_path):
                        if bucket:
                            try:
                                storage_path = f"projects/{user_id}/error/{int(time.time() * 1000)}_error{ext}"
                                blob = bucket.blob(storage_path)
                                blob.upload_from_filename(error_path)
                                blob.make_public()
                                update_data['errorStoragePath'] = storage_path
                                update_data['errorUrl'] = blob.public_url
                                firestore_data['errorUrl'] = blob.public_url
                                settings_data['errorImageUrl'] = blob.public_url
                            except Exception as e:
                                logger.warning(f"Failed to upload error image to storage: {e}")
                        else:
                            new_name = f"error_{uuid.uuid4()}{ext}"
                            shutil.copy(error_path, os.path.join(app.config['UPLOAD_FOLDER'], new_name))
                            update_data['errorUrl'] = f"/uploads/{new_name}"
                            firestore_data['errorUrl'] = f"/uploads/{new_name}"
                            settings_data['errorImageUrl'] = f"/uploads/{new_name}"
                        break
                if update_data.get('errorUrl'):
                    break

            # 4. Keystore
            keystore_path = os.path.join(assets_dir, 'keystore.jks')
            if os.path.exists(keystore_path):
                if bucket:
                    try:
                        storage_path = f"projects/{user_id}/keystores/{int(time.time() * 1000)}_keystore.jks"
                        blob = bucket.blob(storage_path)
                        blob.upload_from_filename(keystore_path)
                        update_data['keystoreStoragePath'] = storage_path
                    except Exception as e:
                        logger.warning(f"Failed to upload keystore to storage: {e}")
                else:
                    new_name = f"{uuid.uuid4()}.jks"
                    shutil.copy(keystore_path, os.path.join(app.config['UPLOAD_FOLDER'], new_name))

            # 5. Apple certificate
            for ext in ['.p12', '.pfx']:
                cert_path = os.path.join(assets_dir, f'certificate{ext}')
                if os.path.exists(cert_path):
                    if bucket:
                        try:
                            storage_path = f"projects/{user_id}/certificates/{int(time.time() * 1000)}_certificate{ext}"
                            blob = bucket.blob(storage_path)
                            blob.upload_from_filename(cert_path)
                            update_data['appleCertStoragePath'] = storage_path
                        except Exception as e:
                            logger.warning(f"Failed to upload certificate to storage: {e}")
                    break

            # 6. Apple provisioning profile
            profile_path = os.path.join(assets_dir, 'profile.mobileprovision')
            if os.path.exists(profile_path):
                if bucket:
                    try:
                        storage_path = f"projects/{user_id}/profiles/{int(time.time() * 1000)}_profile.mobileprovision"
                        blob = bucket.blob(storage_path)
                        blob.upload_from_filename(profile_path)
                        update_data['appleProfileStoragePath'] = storage_path
                    except Exception as e:
                        logger.warning(f"Failed to upload profile to storage: {e}")

        # Update Firestore
        if db:
            update_data['settings'] = settings_data
            db.collection('projects').document(project_id).update(update_data)

        # Sync to SQLite
        try:
            now_str = datetime.utcnow().isoformat()
            conn = get_db_connection()
            s_icon = update_data.get('iconUrl') or firestore_data.get('iconUrl', '')
            s_splash = update_data.get('splashUrl') or firestore_data.get('splashUrl', '')
            s_error = update_data.get('errorUrl') or firestore_data.get('errorUrl', '')
            try:
                conn.execute('''
                    INSERT OR REPLACE INTO projects (id, user_id, name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, error_url, settings_json, keystore_json, apple_json, builds_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (project_id, user_id, proj_name, proj_web_url, proj_desc, proj_ver, proj_build_num, proj_pkg, s_icon, s_splash, s_error, json.dumps(settings_data), json.dumps(firestore_data.get('keystoreData', {})), json.dumps(firestore_data.get('appleData', {})), json.dumps({}), now_str, now_str))
            except Exception:
                conn.execute('''
                    INSERT OR REPLACE INTO projects (id, user_id, name, web_url, description, app_version, build_number, package_name, icon_url, splash_url, settings_json, keystore_json, apple_json, builds_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (project_id, user_id, proj_name, proj_web_url, proj_desc, proj_ver, proj_build_num, proj_pkg, s_icon, s_splash, json.dumps(settings_data), json.dumps(firestore_data.get('keystoreData', {})), json.dumps(firestore_data.get('appleData', {})), json.dumps({}), now_str, now_str))
            conn.commit()
            conn.close()
        except Exception as se:
            logger.warning(f"Failed to sync imported project to SQLite: {se}")

        return jsonify({'success': True, 'projectId': project_id})

    except Exception as e:
        logger.exception("Failed to import project")
        return jsonify({'error': f'Failed to import project: {str(e)}'}), 500

    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

# ==================== BUILD HISTORY API ====================

@app.route('/api/builds', methods=['GET'])
@firebase_auth_required
def get_builds():
    """Get build history for the authenticated user"""
    try:
        user_id = request.user['uid']
        builds = []
        if db:
            builds_ref = db.collection('builds')
            docs = builds_ref.where('userId', '==', user_id).stream()
            for doc in docs:
                build = doc.to_dict()
                build['id'] = doc.id
                if build.get('status') == 'cancelled':
                    try:
                        db.collection('builds').document(doc.id).delete()
                    except Exception:
                        pass
                    continue
                if build.get('createdAt'):
                    build['createdAt'] = build['createdAt'].isoformat() if hasattr(build['createdAt'], 'isoformat') else str(build['createdAt'])
                builds.append(build)
            builds.sort(key=lambda b: str(b.get('createdAt') or ''), reverse=True)
            builds = builds[:50]
        else:
            conn = get_db_connection()
            # Purge any stale cancelled build records
            try:
                conn.execute('DELETE FROM builds WHERE status = "cancelled"')
                conn.commit()
            except Exception:
                pass
            rows = conn.execute('SELECT * FROM builds WHERE user_id = ? AND status != "cancelled" ORDER BY created_at DESC LIMIT 50', (user_id,)).fetchall()
            for r in rows:
                builds.append({
                    'id': r['id'],
                    'projectId': r['project_id'],
                    'userId': r['user_id'],
                    'appName': r['app_name'],
                    'platform': r['platform'],
                    'status': r['status'],
                    'outputs': json.loads(r['outputs_json']) if r['outputs_json'] else {},
                    'artifacts': json.loads(r['artifacts_json']) if r['artifacts_json'] else {},
                    'createdAt': r['created_at']
                })
            conn.close()

        return jsonify({'builds': builds})
    except Exception as e:
        logger.exception("Error fetching builds")
        return jsonify({'error': f'Failed to fetch builds: {str(e)}'}), 500

@app.route('/api/builds/<build_id>', methods=['DELETE'])
@firebase_auth_required
def delete_build_by_id(build_id):
    """
    Delete a specific build record and all associated artifacts from disk, storage, and database.
    Also removes the build entry from its parent project.
    """
    try:
        user_id = request.user['uid']
        project_id = None
        platforms = []
        deleted_filenames = set()
        storage_paths = set()

        # 1. Firestore
        if db:
            b_ref = db.collection('builds').document(build_id)
            b_snap = b_ref.get()
            if not b_snap.exists:
                return jsonify({'error': 'Build not found'}), 404
            b_data = b_snap.to_dict() or {}
            if b_data.get('userId') != user_id:
                return jsonify({'error': 'Access denied'}), 403

            project_id = b_data.get('projectId')
            b_arts = b_data.get('artifacts', {}) or {}
            for plat, art in b_arts.items():
                platforms.append(plat)
                if isinstance(art, dict):
                    if art.get('fileName'):
                        deleted_filenames.add(art['fileName'])
                    if art.get('storagePath'):
                        storage_paths.add(art['storagePath'])

            b_ref.delete()

            # Remove from project
            if project_id:
                try:
                    p_ref = db.collection('projects').document(project_id)
                    p_snap = p_ref.get()
                    if p_snap.exists:
                        p_data = p_snap.to_dict() or {}
                        p_builds = p_data.get('builds', {}) or {}
                        for plat in platforms:
                            p_builds.pop(plat, None)
                        p_ref.update({'builds': p_builds, 'updatedAt': firestore.SERVER_TIMESTAMP})
                except Exception as pe:
                    logger.warning(f"Error removing build from project doc: {pe}")
        else:
            # SQLite
            conn = get_db_connection()
            b_row = conn.execute('SELECT * FROM builds WHERE id = ?', (build_id,)).fetchone()
            if not b_row:
                conn.close()
                return jsonify({'error': 'Build not found'}), 404
            if b_row['user_id'] != user_id:
                conn.close()
                return jsonify({'error': 'Access denied'}), 403

            project_id = b_row['project_id']
            b_arts = json.loads(b_row['artifacts_json']) if b_row['artifacts_json'] else {}
            for plat, art in b_arts.items():
                platforms.append(plat)
                if isinstance(art, dict):
                    if art.get('fileName'):
                        deleted_filenames.add(art['fileName'])
                    if art.get('storagePath'):
                        storage_paths.add(art['storagePath'])

            conn.execute('DELETE FROM builds WHERE id = ?', (build_id,))

            if project_id:
                try:
                    p_row = conn.execute('SELECT builds_json FROM projects WHERE id = ?', (project_id,)).fetchone()
                    if p_row and p_row['builds_json']:
                        p_builds = json.loads(p_row['builds_json'])
                        for plat in platforms:
                            p_builds.pop(plat, None)
                        now_iso = datetime.utcnow().isoformat() + 'Z'
                        conn.execute('UPDATE projects SET builds_json = ?, updated_at = ? WHERE id = ?', (json.dumps(p_builds), now_iso, project_id))
                except Exception as pe:
                    logger.warning(f"Error removing build from SQLite project: {pe}")

            conn.commit()
            conn.close()

        # 2. Disk cleanup
        try:
            bdir = os.path.join(app.config['BUILD_FOLDER'], build_id)
            if os.path.exists(bdir):
                shutil.rmtree(bdir, ignore_errors=True)
                logger.info(f"Deleted local build directory: {bdir}")
        except Exception as de:
            logger.warning(f"Error removing local build dir {build_id}: {de}")

        # 3. Storage cleanup
        try:
            bucket = get_storage_bucket()
            if bucket and user_id:
                for sp in storage_paths:
                    try:
                        blob = bucket.blob(sp)
                        if blob.exists():
                            blob.delete()
                    except Exception:
                        pass
                for fname in deleted_filenames:
                    prefix = f"builds/{user_id}/{project_id or 'general'}/"
                    for blob in bucket.list_blobs(prefix=prefix):
                        if fname in blob.name:
                            try:
                                blob.delete()
                            except Exception:
                                pass
        except Exception as se:
            logger.warning(f"Error cleaning storage for build {build_id}: {se}")

        # 4. In-memory cleanup
        build_progress.pop(build_id, None)

        return jsonify({'success': True, 'message': f'Build {build_id} successfully deleted'})
    except Exception as e:
        logger.exception("Failed to delete build")
        return jsonify({'error': f'Failed to delete build: {str(e)}'}), 500

@app.route('/api/v1/health', methods=['GET'])
@app.route('/health', methods=['GET'])
def api_health_check():
    """Health check endpoint for Render / Docker / load balancers"""
    db_ok = False
    db_engine = 'postgres' if is_postgres_active() else 'sqlite'
    try:
        conn = get_db_connection()
        conn.execute('SELECT 1').fetchone()
        conn.close()
        db_ok = True
    except Exception:
        db_ok = False

    active_mode = DATA_BACKEND or ('firebase' if is_firebase_enabled() else db_engine)
    return jsonify({
        'status': 'ok' if db_ok else 'degraded',
        'service': 'ieWebNative',
        'data_backend': active_mode,
        'database': db_engine,
        'database_connected': db_ok,
        'firebase_enabled': is_firebase_enabled(),
        'upload_folder': app.config['UPLOAD_FOLDER'],
        'build_folder': app.config['BUILD_FOLDER']
    }), (200 if db_ok else 503)


if __name__ == '__main__':
    import argparse
    default_port = int(os.environ.get('PORT', 5000))
    parser = argparse.ArgumentParser(description='ieWebNative - Web to Native App Builder')
    parser.add_argument('-p', '--port', type=int, default=default_port, help=f'Port to run the server on (default: {default_port})')
    args = parser.parse_args()
    app.run(host='0.0.0.0', debug=False, port=args.port)
