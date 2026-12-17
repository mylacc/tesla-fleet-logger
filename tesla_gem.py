import os
import sys
import json
import time
import base64
import hashlib
import token_store
from token_store import KeychainAccessDenied
from requests_oauthlib import OAuth2Session
from datetime import datetime, timedelta
from dashboard_builder import generate_dashboard_html
from efficiency import (
    supercharger_kwh_by_month, wall_connector_kwh_by_month, log_wall_connector,
    monthly_driving_temps, build_monthly_efficiency
)


# --- SIMPLE DOTENV PARSER ---
def load_dotenv(dotenv_path='.env'):
    if os.path.exists(dotenv_path):
        with open(dotenv_path, 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    if '=' in line:
                        key, val = line.split('=', 1)
                        # Clean up quotes if present
                        key = key.strip()
                        val = val.strip().strip('"').strip("'")
                        os.environ[key] = val

# Load .env configurations if present
load_dotenv()

# Allow insecure HTTP transport for local OAuth redirects (e.g. http://localhost)
os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'

# --- CONFIGURATION & PATHS ---
TOKEN_FILE = 'tesla_token.json'
# Own Keychain entry: the solar pipeline stores its energy-only token under
# TeslaFleetAPI/auth_token, which would otherwise overwrite this vehicle token.
KEYCHAIN_SERVICE = os.getenv('TESLA_KEYCHAIN_SERVICE', 'TeslaFleetLogger')
KEYCHAIN_ACCOUNT = 'auth_token'
DATA_DIR = os.getenv('TESLA_DATA_DIR', '.')
if DATA_DIR != '.':
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception as e:
        print(f"DEBUG: Could not access or create TESLA_DATA_DIR '{DATA_DIR}': {e}. Falling back to './data'.")
        DATA_DIR = './data'
        os.makedirs(DATA_DIR, exist_ok=True)
else:
    os.makedirs(DATA_DIR, exist_ok=True)

ODOMETER_FILE = os.path.join(DATA_DIR, 'odometer_history.json')
HOME_CHARGE_FILE = os.path.join(DATA_DIR, 'home_charge_history.json')
SUPER_CHARGE_FILE = os.path.join(DATA_DIR, 'super_charger_charge_history.json')
ALL_CHARGE_FILE = os.path.join(DATA_DIR, 'all_charge_history.json')
DX_SESSIONS_CACHE_FILE = os.path.join(DATA_DIR, 'dx_sessions_cache.json')
DASHBOARD_HTML_FILE = os.path.join(DATA_DIR, 'dashboard.html')
INDEX_HTML_FILE = os.path.join(DATA_DIR, 'index.html')
VEHICLE_SNAPSHOT_FILE = os.path.join(DATA_DIR, 'vehicle_snapshots.json')
WALL_CONNECTOR_FILE = os.path.join(DATA_DIR, 'wall_connector_history.json')
WEATHER_CACHE_FILE = os.path.join(DATA_DIR, 'monthly_weather_cache.json')

# Optional: efficiency-vs-temperature chart inputs
WALL_CONNECTOR_HOST = os.getenv('TESLA_WALL_CONNECTOR_HOST', '').strip()
HOME_LAT = os.getenv('TESLA_HOME_LAT', '').strip()
HOME_LON = os.getenv('TESLA_HOME_LON', '').strip()
DRIVE_HOURS = os.getenv('TESLA_DRIVE_HOURS', '7-21').strip()

CLIENT_ID = os.getenv('TESLA_CLIENT_ID', 'ownerapi')
CLIENT_SECRET = os.getenv('TESLA_CLIENT_SECRET', '')
REDIRECT_URI = os.getenv('TESLA_REDIRECT_URI', 'https://auth.tesla.com/void/callback')
AUTH_URL = os.getenv('TESLA_AUTH_URL', 'https://auth.tesla.com/oauth2/v3/authorize')
TOKEN_URL = os.getenv('TESLA_TOKEN_URL', 'https://auth.tesla.com/oauth2/v3/token')
BASE_URL = os.getenv('TESLA_BASE_URL', 'https://owner-api.teslamotors.com/')
SCOPES = ['openid', 'email', 'offline_access']
# Note: Official Fleet API scopes usually include: openid offline_access vehicle_device_data vehicle_cmds vehicle_charging_cmds
if os.getenv('TESLA_SCOPES'):
    SCOPES = [s.strip() for s in os.getenv('TESLA_SCOPES').split(',')]

APP_USER_AGENT = 'TeslaApp/4.10.0'

def save_token(token):
    try:
        token_store.set(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, json.dumps(token))
        print("DEBUG: Token securely updated and saved in system keychain.")
        if os.path.exists(TOKEN_FILE):
            os.remove(TOKEN_FILE)
    except Exception as e:
        print(f"DEBUG: Failed to save token to system keychain: {e}")
        # Fallback to a local file (e.g. over SSH, where the keychain is locked)
        # so a refreshed token is never lost. The next run migrates it.
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(token, f)
        print("DEBUG: Token saved to local file (fallback).")

# Set when the keychain holds a token that could not be read, so main() can
# tell "never logged in" apart from "keychain refused".
KEYCHAIN_READ_ERROR = None

def load_token():
    global KEYCHAIN_READ_ERROR
    # 1. A local file is newer than the keychain (it is only written when
    #    saving to the keychain failed), so prefer it and migrate it.
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, 'r') as f:
                token = json.load(f)
            try:
                token_store.set(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, json.dumps(token))
                os.remove(TOKEN_FILE)
                print("DEBUG: Successfully migrated local plaintext token file to secure system keychain.")
            except Exception as e:
                print(f"DEBUG: Failed to migrate token to system keychain: {e}")
            return token
        except Exception as e:
            print(f"DEBUG: Failed to read local token file: {e}")

    # 2. The keychain
    try:
        token_data = token_store.get(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
        if token_data:
            return json.loads(token_data)
    except Exception as e:
        KEYCHAIN_READ_ERROR = e
        print(f"DEBUG: Failed to read from system keychain: {e}")
    return None

def delete_token():
    try:
        token_store.delete(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
        print("DEBUG: Deleted invalid token from system keychain.")
    except Exception as e:
        print(f"DEBUG: Failed to delete token from system keychain: {e}")
    if os.path.exists(TOKEN_FILE):
        try:
            os.remove(TOKEN_FILE)
            print("DEBUG: Deleted local token file.")
        except Exception:
            pass

def wake_vehicle(oauth, vehicle_id):
    """Checks if the car is online; if not, sends wake command and waits."""
    print("Checking vehicle state...")
    retries = 0
    max_retries = 12  # 12 * 5 seconds = 1 minute timeout

    while retries < max_retries:
        response = oauth.get(f'{BASE_URL.rstrip("/")}/api/1/vehicles/{vehicle_id}')
        body = response.json()
        if not body.get('response'):
            print(f"Vehicle state request failed: {body.get('error') or response.status_code}")
            return False
        state = body['response'].get('state')
        
        if state == 'online':
            print("Vehicle is online and ready.")
            return True
        
        if retries == 0:
            print(f"Vehicle is {state}. Sending wake command...")
            oauth.post(f'{BASE_URL.rstrip("/")}/api/1/vehicles/{vehicle_id}/wake_up')
        
        print(f"Waiting for vehicle to wake... (Attempt {retries + 1}/{max_retries})")
        time.sleep(5)
        retries += 1
    
    print("Timeout: Vehicle failed to wake up.")
    return False

def main():
    token = load_token()
    
    # Configure auto-refresh arguments. Include client_secret if official Fleet API is used.
    refresh_kwargs = {'client_id': CLIENT_ID}
    if CLIENT_SECRET:
        refresh_kwargs['client_secret'] = CLIENT_SECRET

    oauth = OAuth2Session(
        CLIENT_ID, token=token, redirect_uri=REDIRECT_URI, scope=SCOPES,
        auto_refresh_url=TOKEN_URL, auto_refresh_kwargs=refresh_kwargs,
        token_updater=save_token
    )
    oauth.headers.update({'X-Tesla-User-Agent': APP_USER_AGENT, 'User-Agent': 'Tesla/2.7.0'})

    # --- AUTHENTICATION ---
    if not token:
        if not sys.stdin.isatty():
            # Unattended run (launchd, cron): nobody can complete a login, so
            # stop here with the reason instead of waiting for input.
            if KEYCHAIN_READ_ERROR is not None:
                print("ERROR: The saved token is in the keychain but could not be read "
                      f"without a confirmation dialog ({KEYCHAIN_READ_ERROR}).")
                print("Fix: run '.venv/bin/python tesla_gem.py' once in Terminal on this Mac "
                      "and answer the keychain dialog with Always Allow (or log in again).")
            else:
                print("ERROR: No saved Tesla token. Run '.venv/bin/python tesla_gem.py' once "
                      "in Terminal to log in.")
            sys.exit(2)
        print("No cached token found. Starting OAuth 2.0 authorization flow...")
        code_verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b'=')
        unencoded_digest = hashlib.sha256(code_verifier).digest()
        code_challenge = base64.urlsafe_b64encode(unencoded_digest).rstrip(b'=')
        authorization_url, _ = oauth.authorization_url(AUTH_URL, code_challenge=code_challenge, code_challenge_method='S256')
        
        print("\n" + "="*80)
        print(" OAUTH 2.0 AUTHENTICATION REQUIRED")
        print("="*80)
        print(f"1. Open the following URL in your web browser:")
        print(f"   {authorization_url}")
        print("\n2. Log in using your Tesla account and approve access permissions.")
        print("3. Once completed, your browser will redirect you to a new URL.")
        print(f"   (It might be a blank page or a redirection to: {REDIRECT_URI})")
        print("4. Copy the entire redirect URL from your browser's address bar.")
        print("="*80 + "\n")
        
        authorization_response = input('Enter the full callback/redirect URL:\n').strip()
        
        fetch_kwargs = {
            'authorization_response': authorization_response,
            'code_verifier': code_verifier,
            'include_client_id': True
        }
        if CLIENT_SECRET:
            fetch_kwargs['client_secret'] = CLIENT_SECRET
            
        token = oauth.fetch_token(TOKEN_URL, **fetch_kwargs)
        save_token(token)

    # --- VEHICLE LOGIC ---
    try:
        # Get vehicle list to find the ID
        products = oauth.get(f'{BASE_URL.rstrip("/")}/api/1/products').json()
        if not products.get('response'):
            print("No vehicles found.")
            print(f"DEBUG: Raw products response from API:\n{json.dumps(products, indent=2)}")
            sys.exit(1)

        vehicle = products['response'][0]
        vehicle_id = str(vehicle['id'])
        display_name = vehicle.get('display_name', 'Unnamed Vehicle')
        vin = vehicle.get('vin', 'Unknown VIN')
        state = vehicle.get('state', 'Unknown State')
        
        print("\n" + "="*80)
        print(" VEHICLE IDENTIFIED")
        print("="*80)
        print(f"Name:  {display_name}")
        print(f"VIN:   {vin}")
        print(f"ID:    {vehicle_id}")
        print(f"State: {state}")
        print("="*80 + "\n")

        # WAKE UP THE CAR
        if not wake_vehicle(oauth, vehicle_id):
            sys.exit(1)  # Stop if car won't wake

        # Now that car is online, get all data
        charge_resp = oauth.post(f'{BASE_URL.rstrip("/")}/api/1/vehicles/{vehicle_id}/charge_history')
        charge_data = charge_resp.json()
        print(f"DEBUG: Raw legacy charge_history response (expect stub):\n{json.dumps(charge_data, indent=2)}")

        # Fetch using official modern endpoint (paginated and cached incrementally to avoid redundant queries)
        cached_sessions = []
        if os.path.exists(DX_SESSIONS_CACHE_FILE):
            try:
                with open(DX_SESSIONS_CACHE_FILE, 'r') as f:
                    cached_sessions = json.load(f)
                if not isinstance(cached_sessions, list):
                    cached_sessions = []
            except Exception as cache_err:
                print(f"DEBUG: Failed to load sessions cache: {cache_err}")
                cached_sessions = []

        cached_ids = {s.get('sessionId') for s in cached_sessions if s.get('sessionId')}

        sessions = []
        new_sessions = []
        try:
            page_no = 1
            page_size = 50
            found_existing = False
            while not found_existing:
                url = f'{BASE_URL.rstrip("/")}/api/1/dx/charging/history?vin={vin}&pageSize={page_size}&pageNo={page_no}'
                dx_charge_resp = oauth.get(url)
                if dx_charge_resp.status_code != 200:
                    print(f"DEBUG: Official dx/charging/history page {page_no} failed with status code {dx_charge_resp.status_code}")
                    break
                page_data = dx_charge_resp.json()
                data_list = page_data.get('data', [])
                if not data_list:
                    break
                
                for s in data_list:
                    sid = s.get('sessionId')
                    if sid in cached_ids:
                        found_existing = True
                        break
                    new_sessions.append(s)
                
                if len(data_list) < page_size or found_existing:
                    break
                page_no += 1
            
            sessions = new_sessions + cached_sessions
            print(f"DEBUG: Successfully fetched {len(new_sessions)} new Supercharger sessions from official API. Total cached: {len(sessions)}")
            
            # Save updated cache back to file
            try:
                with open(DX_SESSIONS_CACHE_FILE, 'w') as f:
                    json.dump(sessions, f, indent=4)
            except Exception as cache_err:
                print(f"DEBUG: Failed to save sessions cache: {cache_err}")
        except Exception as dx_err:
            print(f"DEBUG: Failed calling official dx charging history: {dx_err}")
            # Fall back to cached sessions if API query fails
            sessions = cached_sessions

        def load_json_file(path):
            if os.path.exists(path):
                with open(path, 'r') as f: return json.load(f)
            return {}

        home_charging = load_json_file(HOME_CHARGE_FILE)
        super_charging = load_json_file(SUPER_CHARGE_FILE)
        all_charging = load_json_file(ALL_CHARGE_FILE)
        odometer_history = load_json_file(ODOMETER_FILE)

        total_sc_savings = 0.0

        # Process official charging history sessions
        for session in sessions:
            charge_start = session.get('chargeStartDateTime')
            if not charge_start:
                continue
            
            try:
                dt = datetime.fromisoformat(charge_start)
                sec_str = str(int(dt.timestamp()))
            except Exception as ts_err:
                print(f"DEBUG: Failed to parse timestamp {charge_start}: {ts_err}")
                continue
            
            # Find the charging fee to extract usage (energy) and rate info
            charging_fee = None
            for fee in session.get('fees', []):
                if fee.get('feeType') == 'CHARGING':
                    charging_fee = fee
                    break
            
            if not charging_fee:
                continue
            
            energy = float(charging_fee.get('usageBase', 0.0))
            pricing_type = charging_fee.get('pricingType')
            rate_base = float(charging_fee.get('rateBase', 0.0))
            
            # Save parsed energy to local history
            energy_str = str(round(energy))
            super_charging[sec_str] = energy_str
            all_charging[sec_str] = energy_str

            # Update dynamic savings for free sessions
            if pricing_type == 'NO_CHARGE':
                total_sc_savings += energy * rate_base

        # Process Odometer (Guaranteed online now)
        v_data_resp = oauth.get(f'{BASE_URL.rstrip("/")}/api/1/vehicles/{vehicle_id}/vehicle_data').json()
        v_data = v_data_resp.get('response', {})
        if isinstance(v_data, str):
            try:
                v_data = json.loads(v_data)
            except Exception:
                v_data = {}

        if not isinstance(v_data, dict):
            print(f"DEBUG: Could not parse valid vehicle_data response. Raw payload:\n{json.dumps(v_data_resp, indent=2)}")
            return

        ts = str(v_data['vehicle_state']['timestamp'])
        odo = str(v_data['vehicle_state']['odometer'])

        # Snapshot of the car's own readings for this run (outside temp is in °C)
        snapshots = load_json_file(VEHICLE_SNAPSHOT_FILE)
        charge_state = v_data.get('charge_state', {}) or {}
        snapshots[datetime.now().replace(microsecond=0).isoformat()] = {
            'odometer': v_data['vehicle_state'].get('odometer'),
            'outside_temp_c': (v_data.get('climate_state', {}) or {}).get('outside_temp'),
            'battery_level': charge_state.get('battery_level'),
            'usable_battery_level': charge_state.get('usable_battery_level'),
            'charge_energy_added': charge_state.get('charge_energy_added'),
            'charging_state': charge_state.get('charging_state'),
        }
        with open(VEHICLE_SNAPSHOT_FILE, "w") as f: json.dump(snapshots, f, indent=4, sort_keys=True)

        if WALL_CONNECTOR_HOST:
            log_wall_connector(WALL_CONNECTOR_HOST, WALL_CONNECTOR_FILE)
        
        def parse_key_to_datetime(k):
            k = k.strip()
            if ' (' in k:
                parts = k.split(' (')[0].strip()
                if ' ' in parts:
                    try:
                        return datetime.strptime(parts, "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        pass
                try:
                    return datetime.strptime(parts, "%Y-%m-%d")
                except ValueError:
                    pass
            try:
                val = float(k)
                if val > 3 * 10**9:
                    val = val / 1000.0
                return datetime.fromtimestamp(val)
            except Exception:
                return datetime.now()

        # Parse all existing entries
        raw_entries = []
        for k, v in odometer_history.items():
            # Skip baseline calculations to prevent old calculations from corrupting fresh interpolation
            if 'Baseline' in k:
                continue
            dt_entry = parse_key_to_datetime(k)
            try:
                val = float(v)
                raw_entries.append((dt_entry, val))
            except Exception:
                continue

        # Add the newly fetched current reading
        try:
            new_ts_val = float(ts)
            if new_ts_val > 3 * 10**9:
                new_ts_val = new_ts_val / 1000.0
            current_dt = datetime.fromtimestamp(new_ts_val)
        except Exception:
            current_dt = datetime.now()
            
        try:
            current_odo = float(odo)
            raw_entries.append((current_dt, current_odo))
        except Exception:
            pass

        # Deduplicate raw entries by local date (YYYY-MM-DD)
        # Keep only the latest reading on any given day
        raw_entries.sort(key=lambda x: x[0])
        daily_groups = {}
        for dt_val, odo_val in raw_entries:
            date_str = dt_val.strftime("%Y-%m-%d")
            daily_groups[date_str] = (dt_val, odo_val)
            
        deduped_raw = sorted(daily_groups.values(), key=lambda x: x[0])

        # Generate 1st-of-the-month baselines via linear interpolation
        baselines = []
        if len(deduped_raw) >= 2:
            earliest_dt = deduped_raw[0][0]
            latest_dt = deduped_raw[-1][0]
            
            # Start from the month after the earliest reading's month, up to the latest reading's month
            curr_year = earliest_dt.year
            curr_month = earliest_dt.month
            
            curr_month += 1
            if curr_month > 12:
                curr_month = 1
                curr_year += 1
                
            while datetime(curr_year, curr_month, 1) <= latest_dt:
                target_dt = datetime(curr_year, curr_month, 1)
                
                # Check if we have an exact raw reading on the 1st of this month
                exact_reading = None
                for dt_val, odo_val in deduped_raw:
                    if dt_val.year == curr_year and dt_val.month == curr_month and dt_val.day == 1:
                        exact_reading = odo_val
                        break
                        
                if exact_reading is not None:
                    baselines.append((target_dt, exact_reading, False))
                else:
                    # Linearly interpolate between closest raw reading before and after target_dt
                    before = None
                    after = None
                    for dt_val, odo_val in deduped_raw:
                        if dt_val < target_dt:
                            before = (dt_val, odo_val)
                        elif dt_val > target_dt and after is None:
                            after = (dt_val, odo_val)
                            break
                            
                    if before and after:
                        ts_before = before[0].timestamp()
                        ts_after = after[0].timestamp()
                        ts_target = target_dt.timestamp()
                        
                        odo_before = before[1]
                        odo_after = after[1]
                        
                        fraction = (ts_target - ts_before) / (ts_after - ts_before)
                        interpolated_odo = odo_before + (odo_after - odo_before) * fraction
                        baselines.append((target_dt, interpolated_odo, True))
                
                curr_month += 1
                if curr_month > 12:
                    curr_month = 1
                    curr_year += 1

        # Reconstruct the final sorted history dictionary
        final_history = {}
        for i, (dt_val, odo_val) in enumerate(deduped_raw):
            is_current = (i == len(deduped_raw) - 1)
            if is_current:
                key = dt_val.strftime("%Y-%m-%d %H:%M:%S (Current Reading)")
            else:
                key = dt_val.strftime("%Y-%m-%d %H:%M:%S (Raw Reading)")
            final_history[key] = f"{odo_val:.2f}"
            
        for target_dt, odo_val, is_estimated in baselines:
            month_name = target_dt.strftime("%B %Y")
            if is_estimated:
                key = target_dt.strftime(f"%Y-%m-%d ({month_name} Start Estimated Baseline)")
            else:
                key = target_dt.strftime(f"%Y-%m-%d ({month_name} Start Baseline)")
            final_history[key] = f"{odo_val:.2f}"
            
        odometer_history = final_history

        # Write Files
        with open(ODOMETER_FILE, "w") as f: json.dump(odometer_history, f, indent=4, sort_keys=True)
        with open(HOME_CHARGE_FILE, "w") as f: json.dump(home_charging, f, indent=4, sort_keys=True)
        with open(SUPER_CHARGE_FILE, "w") as f: json.dump(super_charging, f, indent=4, sort_keys=True)
        with open(ALL_CHARGE_FILE, "w") as f: json.dump(all_charging, f, indent=4, sort_keys=True)

        # Calculate and Output Odometer Statistics
        if len(deduped_raw) >= 2:
            earliest_dt, earliest_odo = deduped_raw[0]
            latest_dt, latest_odo = deduped_raw[-1]
            
            total_miles = latest_odo - earliest_odo
            total_days = (latest_dt - earliest_dt).total_seconds() / 86400.0
            
            if total_days > 0:
                months_in_life = total_days / 30.4375
                years_in_life = total_days / 365.25
                
                avg_monthly_lifetime = total_miles / months_in_life
                avg_yearly_lifetime = total_miles / years_in_life
                
                print("\n" + "="*80)
                print(" ODOMETER STATISTICS")
                print("="*80)
                print(f"Average Monthly Miles (Lifetime): {avg_monthly_lifetime:.2f} miles/month")
                print(f"Average Yearly Miles (Lifetime):  {avg_yearly_lifetime:.2f} miles/year")
                
                def interpolate_odo_at_date(target_dt, raw_data):
                    if target_dt <= raw_data[0][0]:
                        return None
                    if target_dt >= raw_data[-1][0]:
                        return raw_data[-1][1]
                    before = None
                    after = None
                    for dt_val, odo_val in raw_data:
                        if dt_val <= target_dt:
                            before = (dt_val, odo_val)
                        elif dt_val > target_dt and after is None:
                            after = (dt_val, odo_val)
                            break
                    if before and after:
                        ts_before = before[0].timestamp()
                        ts_after = after[0].timestamp()
                        ts_target = target_dt.timestamp()
                        odo_before = before[1]
                        odo_after = after[1]
                        fraction = (ts_target - ts_before) / (ts_after - ts_before)
                        return odo_before + (odo_after - odo_before) * fraction
                    return None

                # 3 Months Stats (90 days)
                t_3m = latest_dt - timedelta(days=90)
                odo_3m = interpolate_odo_at_date(t_3m, deduped_raw)
                if odo_3m is not None:
                    miles_3m = latest_odo - odo_3m
                    avg_monthly_3m = miles_3m / (90.0 / 30.4375)
                    print(f"Average Monthly Miles (Last 3m):  {avg_monthly_3m:.2f} miles/month")
                else:
                    print("Average Monthly Miles (Last 3m):  Insufficient history (>90 days required)")

                # 6 Months Stats (180 days)
                t_6m = latest_dt - timedelta(days=180)
                odo_6m = interpolate_odo_at_date(t_6m, deduped_raw)
                if odo_6m is not None:
                    miles_6m = latest_odo - odo_6m
                    avg_monthly_6m = miles_6m / (180.0 / 30.4375)
                    print(f"Average Monthly Miles (Last 6m):  {avg_monthly_6m:.2f} miles/month")
                else:
                    print("Average Monthly Miles (Last 6m):  Insufficient history (>180 days required)")
                print("="*80 + "\n")

        # Calculate monthly distance driven from baselines
        monthly_distance_map = {}
        if 'baselines' in locals() and len(baselines) >= 2:
            sorted_base = sorted(baselines, key=lambda x: x[0])
            for b_idx in range(1, len(sorted_base)):
                prev_dt, prev_odo, _ = sorted_base[b_idx - 1]
                curr_dt, curr_odo, _ = sorted_base[b_idx]
                m_key = prev_dt.strftime("%Y-%m")
                monthly_distance_map[m_key] = max(0.0, curr_odo - prev_odo)

        # Monthly efficiency (mi/kWh) against average temperature during driving hours
        home_kwh_map = wall_connector_kwh_by_month(WALL_CONNECTOR_FILE) if WALL_CONNECTOR_HOST else {}
        temps_map = {}
        if HOME_LAT and HOME_LON and monthly_distance_map:
            try:
                hours = tuple(int(h) for h in DRIVE_HOURS.split('-', 1))
                temps_map = monthly_driving_temps(
                    sorted(monthly_distance_map.keys()), float(HOME_LAT), float(HOME_LON),
                    WEATHER_CACHE_FILE, drive_hours=hours
                )
            except ValueError as e:
                print(f"DEBUG: Invalid TESLA_HOME_LAT/LON or TESLA_DRIVE_HOURS: {e}")
        monthly_efficiency = build_monthly_efficiency(
            monthly_distance_map, supercharger_kwh_by_month(sessions), home_kwh_map,
            temps_map, home_kwh_logged=bool(WALL_CONNECTOR_HOST)
        )
        efficiency_meta = {
            'energy_source': 'Supercharger + Wall Connector kWh' if WALL_CONNECTOR_HOST else 'Supercharger kWh only (home charging not logged)',
            'temp_source': f'Avg outdoor °F, {DRIVE_HOURS}h local, at home location' if temps_map else 'No temperature (set TESLA_HOME_LAT / TESLA_HOME_LON)',
        }

        # Calculate total supercharging kWh
        total_supercharging_kwh = sum(
            float(fee.get('usageBase', 0.0))
            for s in sessions
            for fee in s.get('fees', [])
            if fee.get('feeType') == 'CHARGING'
        )

        vehicle_info = {
            'name': display_name,
            'vin': vin,
            'id': vehicle_id,
            'state': state,
            'last_synced': datetime.now().strftime("%B %d, %Y at %I:%M %p")
        }

        stats_dict = {
            'total_savings_usd': total_sc_savings,
            'total_supercharging_kwh': total_supercharging_kwh,
            'total_sessions_count': len(sessions),
            'lifetime_avg_monthly': avg_monthly_lifetime if 'avg_monthly_lifetime' in locals() else 0.0,
            'lifetime_avg_yearly': avg_yearly_lifetime if 'avg_yearly_lifetime' in locals() else 0.0,
            'avg_monthly_3m': avg_monthly_3m if 'avg_monthly_3m' in locals() and odo_3m else 0.0,
            'avg_monthly_6m': avg_monthly_6m if 'avg_monthly_6m' in locals() and odo_6m else 0.0,
            'monthly_distance_map': monthly_distance_map,
            'monthly_efficiency': monthly_efficiency,
            'efficiency_meta': efficiency_meta
        }

        # Generate standalone Web Dashboard (dashboard.html and index.html for GitHub Pages)
        generate_dashboard_html(vehicle_info, odometer_history, sessions, stats_dict, DASHBOARD_HTML_FILE)
        generate_dashboard_html(vehicle_info, odometer_history, sessions, stats_dict, INDEX_HTML_FILE)

        print(f"Success. Savings: ${total_sc_savings:.2f}")

        if '--serve' in sys.argv or '-s' in sys.argv:
            import http.server
            import socketserver
            import webbrowser
            PORT = 8080
            class Handler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=DATA_DIR, **kwargs)
            print(f"\n🚀 Launching local Web Dashboard server at http://localhost:{PORT}...")
            webbrowser.open(f"http://localhost:{PORT}/dashboard.html")
            with socketserver.TCPServer(("", PORT), Handler) as httpd:
                try:
                    httpd.serve_forever()
                except KeyboardInterrupt:
                    print("\nServer stopped.")
                    sys.exit(0)

    except Exception as e:
        err_str = str(e)
        if 'login_required' in err_str or 'invalid_grant' in err_str or 'refresh_token' in err_str.lower():
            print("\nStored authentication token has expired or is invalid.")
            delete_token()
            print("Cleared expired token from system keychain. Please run '.venv/bin/python tesla_gem.py' again to log in and re-authenticate.")
        else:
            print(f"An error occurred: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()