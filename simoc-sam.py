"""Script to setup and run SIMOC-SAM."""

import os
import re
import sys
import uuid
import shlex
import shutil
import socket
import pathlib
import inspect
import getpass
import argparse
import datetime
import tempfile
import functools
import subprocess

try:
    from jinja2 import Template
except ModuleNotFoundError:
    # keep running if jinja2 is missing
    Template = None

try:
    from simoc_sam import config as simoc_config
except ModuleNotFoundError:
    # keep running if simoc_sam is not installed yet
    simoc_config = None


HOME = pathlib.Path.home()
SIMOC_SAM_DIR = pathlib.Path(__file__).resolve().parent
CONFIGS_DIR = SIMOC_SAM_DIR / 'configs'
RPI_CONFIG = pathlib.Path('/boot/firmware/config.txt')
SYSTEMD_DIR = pathlib.Path('/etc/systemd/system')
NM_DIR = pathlib.Path('/etc/NetworkManager/system-connections/')
NM_TMPL = CONFIGS_DIR / 'nmconnection.tmpl'
MOSQUITTO_DIR = pathlib.Path('/etc/mosquitto/conf.d/')
HOTSPOT_CONN = 'hotspot'
WIFI_CONN = 'wifi'
VENV_DIR = SIMOC_SAM_DIR / 'venv'
VENV_PY = str(VENV_DIR / 'bin' / 'python3')
DEPS = SIMOC_SAM_DIR / 'requirements.txt'
DEV_DEPS = SIMOC_SAM_DIR / 'dev-requirements.txt'
PYPROJECT = SIMOC_SAM_DIR / 'pyproject.toml'
TMUX_SNAME = 'SAM'  # tmux session name
HOSTNAME = socket.gethostname()

APT_INSTALL = ['nmap', 'vim', 'tcpdump', 'tmux', 'nginx', 'avahi-utils',
               'mosquitto', 'mosquitto-clients', 'util-linux-extra']
APT_REMOVE = ['chromium']

COMMANDS = {}

def cmd(func=None, *, category=None, admin=False, args_hint=None):
    """Decorator to add commands to the COMMANDS dict.

    Can be used bare (@cmd) or with keyword arguments:
        @cmd(category='Services', admin=True, args_hint='sensor1,sensor2')
    Set admin=True to expose the command in the web admin interface.
    """
    def decorator(f):
        f.params = inspect.signature(f).parameters
        f.category = category
        f.admin = admin
        if args_hint is not None:
            f.args_hint = args_hint
        COMMANDS[f.__name__] = f
        return f
    if func is not None:         # called as @cmd without parentheses
        return decorator(func)
    return decorator

def needs_venv(func):
    """Ensure that the venv exist before calling func."""
    @functools.wraps(func)
    def inner(*args, **kwargs):
        if not VENV_DIR.exists():
            print('venv dir missing -- creating it')
            if not setup_venv():
                return False
        return func(*args, **kwargs)
    inner.needs_venv = True
    return inner

def needs_root(func):
    """Ensure that the command is run as root before calling func."""
    @functools.wraps(func)
    def inner(*args, **kwargs):
        if os.geteuid() != 0:
            cmd_name = func.__name__.replace('_', '-')
            cmd_args = [str(a) for a in args]
            cmd_kwargs = [f'--{k.replace("_", "-")}={v}'
                          for k, v in kwargs.items() if v is not None]
            cmd = ['sudo', '--preserve-env=HOME', sys.executable, __file__,
                   cmd_name, *cmd_args, *cmd_kwargs]
            print(f'Running as root: {cmd_name} {" ".join(cmd_args + cmd_kwargs)}')
            result = subprocess.run(cmd, cwd=SIMOC_SAM_DIR)
            return result.returncode == 0
        else:
            return func(*args, **kwargs)
    inner.needs_root = True
    return inner

def run(args, **kwargs):
    print('>>', ' '.join(args))
    print('-'*80)
    result = subprocess.run(args, **kwargs)
    print('-'*80)
    print('<<', result)
    print()
    return not result.returncode


def confirm(question, *, default=True):
    """Prompt for a yes/no answer, accepting the indicated default."""
    choices = 'Y/n' if default else 'y/N'
    while True:
        answer = input(f'{question} [{choices}] ').strip().lower()
        if not answer:
            return default
        if answer in ('y', 'yes'):
            return True
        if answer in ('n', 'no'):
            return False
        print('Please answer yes or no.')


def write_template(path, replacements):
    """Replace {{placeholders}} in a file with the given replacements."""
    template = Template(path.read_text())
    path.write_text(template.render(replacements))


@cmd
def set_admin_password():
    """Set or replace the local admin password used by the web interface."""
    for _ in range(3):
        password = getpass.getpass('Admin password: ')
        repeated = getpass.getpass('Repeat admin password: ')
        if password and password == repeated:
            break
        print('Passwords are empty or do not match. Please try again.')
    else:
        print('Admin password was not set after 3 attempts.')
        return False

    from werkzeug.security import generate_password_hash
    path = simoc_config.admin_password_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(generate_password_hash(password))
    path.chmod(0o600)
    print(f'Admin password saved to {path}')
    return True


@cmd
def setup_admin(*, unsafe=False):
    """Configure the web admin interface interactively."""
    if unsafe:
        print('WARNING: Enabling an unsafe admin interface: no password is '
              'required, and commands and power actions are allowed.')
        simoc_config.update_config_values({
            'admin_enabled': True,
            'admin_secure': False,
            'admin_visible': True,
            'admin_allow_commands': True,
            'admin_allow_power': True,
        })
        print('Admin enabled without authentication. Do not expose this '
              'interface to an untrusted network.')
        return True
    if not confirm('Enable the admin interface in the web frontend?'):
        simoc_config.update_config_values({'admin_enabled': False})
        print('Admin interface disabled.')
        return True
    visible = confirm('Show the Admin button?')
    secure = confirm('Require an admin password?')
    if secure and not set_admin_password():
        print('Admin setup cancelled.')
        return False
    allow_commands = confirm('Allow running system commands?')
    allow_power = confirm('Allow rebooting and shutting down?')
    use_https = confirm('Enable HTTPS with a self-signed certificate?')
    simoc_config.update_config_values({
        'admin_enabled': True,
        'admin_secure': secure,
        'admin_visible': visible,
        'admin_allow_commands': allow_commands,
        'admin_allow_power': allow_power,
        'use_https': use_https,
    })
    if not secure:
        print('WARNING: Admin access has no password. Anyone who can reach '
              'the admin interface can use its enabled features.')
    if secure and not use_https:
        print('WARNING: HTTPS is disabled; admin credentials are sent over '
              'an unencrypted connection.')
    if use_https:
        print('Reloading nginx to apply HTTPS configuration:')
        if not setup_nginx():
            print('Admin settings were saved, but nginx setup failed.')
            return False
    print('Admin interface configured.')
    return True

@cmd
def setup_venv():
    """Create or update the virtualenv and install its dependencies."""
    return (
        run([sys.executable, '-m', 'venv', str(VENV_DIR)]) and
        run([VENV_PY, '-m', 'pip', 'install', '--upgrade', 'pip']) and
        run([VENV_PY, '-m', 'pip', 'install', '-r', str(DEPS)]) and
        run([VENV_PY, '-m', 'pip', 'install', '-r', str(DEV_DEPS)]) and
        run([VENV_PY, '-m', 'pip', 'install', '-e', str(SIMOC_SAM_DIR)])
    )

@cmd
def teardown_venv():
    """Remove the virtualenv."""
    if not VENV_DIR.exists():
        print('No venv dir found.')
        return True
    print(f'Removing venv dir: {VENV_DIR}')
    shutil.rmtree(VENV_DIR)
    print('venv dir removed.')
    return True


@cmd(category='System', admin=True)
def update():
    """Update the code and apply setup changes from the latest version."""
    check_output = subprocess.check_output
    try:
        branch = check_output(['git', 'rev-parse', '--abbrev-ref', 'HEAD'],
                              cwd=SIMOC_SAM_DIR, text=True).strip()
    except subprocess.CalledProcessError:
        print('Error: Failed to get the current branch.')
        return False

    print(f'Updating code to the latest version (current branch: {branch!r}).')
    if not run(['git', 'pull', 'origin', branch], cwd=SIMOC_SAM_DIR):
        print('Update failed: see output above for details.')
        return False
    try:
        changed = check_output(['git', 'diff', '--name-only', 'ORIG_HEAD', 'HEAD'],
                               cwd=SIMOC_SAM_DIR, text=True).splitlines()
    except subprocess.CalledProcessError:
        print('Update was pulled, but failed to inspect the changed files.')
        return False
    success = True
    if {DEPS.name, DEV_DEPS.name, PYPROJECT.name}.intersection(changed):
        print('Dependency files changed; updating the virtual environment...')
        if not setup_venv():
            print('Dependency update failed; see output above for details.')
            success = False
    if any(path.startswith('frontend/') or path == 'configs/simoc_live.tmpl'
           for path in changed):
        print('Frontend files changed; updating the frontend deployment...')
        if not setup_frontend():
            print('Frontend update failed; see output above for details.')
            success = False
    if success:
        print('Update performed successfully.')
    return success

@cmd(category='System', admin=True)
def change_branch(branch):
    """Change the current git branch."""
    if run(["git", "switch", branch], cwd=SIMOC_SAM_DIR):
        return True  # switched successfully
    if not run(["git", "fetch", "origin", branch], cwd=SIMOC_SAM_DIR):
        return False  # branch doesn't exist on origin either
    # try switching again after fetching successfully
    return run(["git", "switch", branch], cwd=SIMOC_SAM_DIR)


target_re = re.compile(r'^(?:([^@]+)@)?([^:]+)(?::([^:]+))?$')
ipv4_re = re.compile(r'^\d+\.\d+\.\d+\.\d+$')  # does it look like an IPv4?
@cmd
def copy_repo(target, *, exclude_venv=True, exclude_git=True):
    """Copy the repository to a remote host using rsync."""
    user, host, path = target_re.fullmatch(target).groups()
    user = user or 'pi'
    path = path or '/home/pi/simoc-sam'
    repo = f'{pathlib.Path(__file__).parent}/'  # rsync wants the trailing /
    excludes = ['--exclude', '**/__pycache__']
    if exclude_venv:
        excludes.extend(['--exclude', 'venv'])
    if exclude_git:
        excludes.extend(['--exclude', '.git'])
    def rsync_cmd(user, host, path):
        return ['rsync', '-avz', *excludes, repo, f'{user}@{host}:{path}']
    try:
        return not subprocess.run(rsync_cmd(user, host, path),
                                  check=True, stderr=subprocess.PIPE).returncode
    except subprocess.CalledProcessError as err:
        stderr = err.stderr.decode('utf-8')
        if (('failure in name resolution' in stderr or
             'Could not resolve hostname' in stderr) and
            not ipv4_re.fullmatch(host) and not host.endswith('.local')):
            print(f'Failed to resolve <{host}>.')
            host += '.local'
            print(f'Retrying with <{host}>...')
            return not subprocess.run(rsync_cmd(user, host, path)).returncode
        else:
            print(stderr)
            return False

@cmd
def copy_repo_venv(target):
    """Copy the repository to a remote host using rsync (includes venv dir)."""
    return copy_repo(target, exclude_venv=False)

@cmd
def copy_repo_git(target):
    """Copy the repository to a remote host using rsync (includes .git dir)."""
    return copy_repo(target, exclude_git=False)


@cmd
def push_update(target=None):
    """Push code updates via git directly to the RPi when in hotspot mode."""
    # get current branch (must match branch on RPi for push to work)
    cmd = ['git', 'rev-parse', '--abbrev-ref', 'HEAD']
    branch = subprocess.check_output(cmd, cwd=SIMOC_SAM_DIR, text=True).strip()
    # determine user@host:path for pushes
    if target:
        match = target_re.fullmatch(target)
        if not match:
            print(f'Error: Invalid target format: {target}')
            print('Expected format: [user@]host[:path]')
            return False
        user, host, path = match.groups()
        user = user or 'pi'
        path = path or '/home/pi/simoc-sam'
    else:
        # use default RPi hotspot IP (NetworkManager 'shared' mode)
        user, host, path = 'pi', '10.42.0.1', '/home/pi/simoc-sam'
    # push the branch to the RPi
    git_url = f'{user}@{host}:{path}'
    print(f'Pushing branch {branch!r} to {git_url}...')
    cmd = ['git', 'push', git_url, branch]
    success = run(cmd, cwd=SIMOC_SAM_DIR)
    if success:
        print(f'Remote branch {branch!r} successfully updated.')
    else:
        print(f'Failed to push updates: see error log above for details.')
    return success


@cmd
def setup_git_remote_push():
    """Enable git push updates from remote machines."""
    # Set receive.denyCurrentBranch = updateInstead to allow pushes
    cmd = ['git', 'config', 'receive.denyCurrentBranch', 'updateInstead']
    return run(cmd, cwd=SIMOC_SAM_DIR)

@cmd
def teardown_git_remote_push():
    """Revert the changes made by setup-git-remote-push."""
    cmd = ['git', 'config', '--unset', 'receive.denyCurrentBranch']
    return run(cmd, cwd=SIMOC_SAM_DIR)


host_re = re.compile(r'^samrpi(\d+)$')
address_re = re.compile(r'^(\s*address\s+)((\d+\.\d+.\d+.)(\d+))(\s*)$')
@cmd
def fix_ip():
    """Ensure that the bat0 IP matches the hostname."""
    bat0 = pathlib.Path('/etc/network/interfaces.d/bat0')
    hostname = socket.gethostname()
    if match := host_re.fullmatch(hostname):
        hostnum = match[1]  # extract e.g. '1' from 'samrpi1'
    else:
        print('Invalid hostname (should be "samrpiN").')
        return False
    updated = False
    found = False
    new_bat0 = []
    with open(bat0) as file:
        for line in file:
            if match := address_re.fullmatch(line):
                found = True
                head, curr_ip, three_octs, last_oct, tail = match.groups()
                new_ip = three_octs + hostnum  # update last octet
                if new_ip != curr_ip:
                    updated = True
                new_bat0.append(head + new_ip + tail)
            else:
                new_bat0.append(line)
    if not found:
        print(f'No address entry found in <{bat0}>.')
        return False
    # rewrite the file and reboot if the IP needs to be updated
    if updated:
        print(f'Updating <{bat0}>...')
        with open(bat0, 'w') as file:
            file.writelines(new_bat0)
        print(f'IP address in <{bat0}> updated from <{curr_ip}> to <{new_ip}>.')
        print('Restarting...')
        return not subprocess.run(['sudo', 'reboot']).returncode
    return True


@cmd(category='Network', admin=True, args_hint='[interface] [ssid] [password]')
@needs_root
def setup_hotspot(interface='wlan0', ssid='SIMOC', password='simoc123'):
    """Setup a hotspot that allows direct connections to the RPi."""
    hotspot_nmconn = NM_DIR / f'{HOTSPOT_CONN}.nmconnection'
    if hotspot_nmconn.exists():
        print('Hotspot already set up.  Use `teardown-hotspot` to remove.')
        return True
    repls = dict(
        conn_id=HOTSPOT_CONN, conn_uuid=uuid.uuid4(), conn_interface=interface,
        wifi_mode='ap', wifi_ssid=ssid, wifi_pass=password, wifi_extra='band=bg\n',
        ipv4_method='shared',
    )
    return setup_nmconn(hotspot_nmconn, repls) and setup_git_remote_push()

@cmd(category='Network', admin=True)
@needs_root
def teardown_hotspot():
    """Revert the changes made by the setup-hotspot command."""
    return teardown_nmconn(HOTSPOT_CONN) and teardown_git_remote_push()


@cmd(category='Network', admin=True, args_hint='ssid password [interface]')
@needs_root
def setup_wifi(ssid, password, interface='wlan0'):
    """Setup a connection to an existing WiFi network."""
    wifi_nmconn = NM_DIR / f'{WIFI_CONN}.nmconnection'
    if wifi_nmconn.exists():
        print('WiFi connection already set up.  Use `teardown-wifi` to remove.')
        return True
    repls = dict(
        conn_id=WIFI_CONN, conn_uuid=uuid.uuid4(), conn_interface=interface,
        wifi_mode='infrastructure', wifi_ssid=ssid, wifi_pass=password,
        ipv4_method='auto',
    )
    return setup_nmconn(wifi_nmconn, repls)

@cmd(category='Network', admin=True)
@needs_root
def teardown_wifi():
    """Revert the changes made by the setup-wifi command."""
    return teardown_nmconn(WIFI_CONN)


def setup_nmconn(nmconn_file, repls):
    """Create and activate a NetworkManager connection."""
    # copy the template in the NetworkManager dir
    shutil.copy(NM_TMPL, nmconn_file)
    # update template with actual values and set permissions/owner
    write_template(nmconn_file, repls)
    nmconn_file.chmod(0o600)
    os.chown(nmconn_file, 0, 0)  # owner is now root
    if not run(['systemctl', 'is-enabled', 'NetworkManager']):
        run(['systemctl', 'enable', 'NetworkManager'])
    # ensure wifi is on and reload connections (will auto-activate interface)
    wifi_enabled = run(['nmcli', 'radio', 'wifi', 'on'])
    conn_reloaded = run(['nmcli', 'connection', 'reload'])
    return wifi_enabled and conn_reloaded

def teardown_nmconn(conn_id):
    """Stop and remove the given NetworkManager connection."""
    return run(['nmcli', 'connection', 'delete', conn_id])


@cmd(category='Services', admin=True)
@needs_root
def setup_mosquitto():
    """Setup and configure a local Mosquitto MQTT broker."""
    if not shutil.which('mosquitto'):
        sys.exit('Mosquitto not found. Install it with `sudo apt install mosquitto`.')
    mosquitto_conf_src = CONFIGS_DIR / 'mosquitto-local.conf'
    mosquitto_conf_dest = MOSQUITTO_DIR / 'simoc-sam.conf'
    if mosquitto_conf_dest.exists():
        print(f'{mosquitto_conf_dest} already exists -- recreating it...')
        mosquitto_conf_dest.unlink()
    shutil.copy(mosquitto_conf_src, mosquitto_conf_dest)
    mosquitto_conf_dest.chmod(0o644)
    os.chown(mosquitto_conf_dest, 0, 0)  # owner is now root
    print(f'Mosquitto configuration deployed to {mosquitto_conf_dest}')
    success = (run(['systemctl', 'enable', 'mosquitto']) and
               run(['systemctl', 'restart', 'mosquitto']))
    if success:
        print('Mosquitto service enabled and started.')
    else:
        print('Failed to enable/start mosquitto service. Check logs with:')
        print('  journalctl -u mosquitto -n 50')
    return success

@cmd(category='Services', admin=True)
@needs_root
def teardown_mosquitto():
    """Revert the changes made by the setup-mosquitto command."""
    stopped = run(['systemctl', 'stop', 'mosquitto'])
    disabled = run(['systemctl', 'disable', 'mosquitto'])
    mosquitto_conf_dest = MOSQUITTO_DIR / 'simoc-sam.conf'
    mosquitto_conf_dest.unlink(missing_ok=True)
    return stopped and disabled


def setup_systemd_unit(name, unit_type='service', enable=True, start=True):
    """Setup a systemd unit by creating symlink and optionally enabling/starting."""
    unit_name = f'{name}.{unit_type}'
    if '@' in name:
        # handle templates, e.g. sensor-runner@scd30 -> sensor-runner@.service
        target_name = f'{name.split("@")[0]}@.{unit_type}'
    else:
        target_name = unit_name
    target_path = CONFIGS_DIR / target_name
    unit_path = SYSTEMD_DIR / unit_name
    if unit_path.exists():
        print(f'{unit_path} already exists -- recreating it...')
        unit_path.unlink()
    unit_path.symlink_to(target_path)
    print(f'Created symlink {unit_path} → {target_path}.')
    enabled = run(['systemctl', 'enable', unit_name]) if enable else True
    started = run(['systemctl', 'restart', unit_name]) if start else True
    return enabled and started

def teardown_systemd_unit(name, unit_type='service', stop=True, disable=True):
    """Optionally stop/disable the unit and then remove the symlink."""
    unit_name = f'{name}.{unit_type}'
    stopped = run(['systemctl', 'stop', unit_name]) if stop else True
    disabled = run(['systemctl', 'disable', unit_name]) if disable else True
    pathlib.Path(SYSTEMD_DIR / unit_name).unlink(missing_ok=True)
    return stopped and disabled


def setup_or_teardown_sensors(function, sensors=None):
    """Setup systemd services that run the sensors."""
    if sensors:
        sensors = sensors.split(',')
    else:
        sensors = simoc_config.sensors
    return all([function(f'sensor-runner@{sensor}') for sensor in sensors])

@cmd(category='Devices', admin=True, args_hint='sensor1,sensor2 (no value = use config values)')
@needs_root
def setup_sensors(sensors=None):
    """Setup systemd services that run the sensors (no value = use config values)."""
    return setup_or_teardown_sensors(setup_systemd_unit, sensors)

@cmd(category='Devices', admin=True, args_hint='sensor1,sensor2 (no value = use config values)')
@needs_root
def teardown_sensors(sensors=None):
    """Revert the changes made by the setup-sensors command (no value = use config values)."""
    return setup_or_teardown_sensors(teardown_systemd_unit, sensors)

def setup_or_teardown_display(function, display=None):
    """Setup/teardown systemd service that runs the display."""
    if display is None:
        display = simoc_config.display
    if not display:
        print('No display specified -- aborting.')
        return False
    return function(f'display-runner@{display}')

@cmd(category='Devices', admin=True, args_hint='display-name (no value = use config value)')
@needs_root
def setup_display(display=None):
    """Setup systemd service that runs the display (no value = use config value)."""
    return setup_or_teardown_display(setup_systemd_unit, display)

@cmd(category='Devices', admin=True, args_hint='display-name (no value = use config value)')
@needs_root
def teardown_display(display=None):
    """Revert the changes made by the setup-display command (no value = use config value)."""
    return setup_or_teardown_display(teardown_systemd_unit, display)


@cmd(category='Services', admin=True)
@needs_root
def setup_siobridge():
    """Setup a systemd service that runs the siobridge."""
    return setup_systemd_unit('siobridge')

@cmd(category='Services', admin=True)
@needs_root
def teardown_siobridge():
    """Revert the changes made by the setup-siobridge command."""
    return teardown_systemd_unit('siobridge')


@cmd(category='Services', admin=True)
@needs_root
def setup_csvwriter():
    """Setup a systemd service that runs the csvwriter."""
    return setup_systemd_unit('csvwriter')

@cmd(category='Services', admin=True)
@needs_root
def teardown_csvwriter():
    """Revert the changes made by the setup-csvwriter command."""
    return teardown_systemd_unit('csvwriter')

@cmd(category='Services', admin=True)
@needs_root
def setup_sqlwriter():
    """Setup a systemd service that runs the sqlwriter."""
    return setup_systemd_unit('sqlwriter')

@cmd(category='Services', admin=True)
@needs_root
def teardown_sqlwriter():
    """Revert the changes made by the setup-sqlwriter command."""
    return teardown_systemd_unit('sqlwriter')

@cmd(category='System', admin=True)
@needs_root
def delete_db():
    """Delete the database and all the sensor data collected."""
    db_path = simoc_config.db_path
    if not db_path.exists():
        print('Database does not exist.')
        return True
    sqlwriter_active = run(['systemctl', 'is-active', 'sqlwriter'])
    if sqlwriter_active:
        teardown_sqlwriter()
    print('Deleting db...', end=' ')
    db_path.unlink(missing_ok=True)
    db_path.with_suffix('.db-wal').unlink(missing_ok=True)
    db_path.with_suffix('.db-shm').unlink(missing_ok=True)
    print('[done]\n')
    if sqlwriter_active:
        return setup_sqlwriter()
    return True


@cmd(category='Frontend', admin=True)
@needs_root
def setup_nginx():
    """Setup nginx to serve the frontend and the socketio backend."""
    if not shutil.which('nginx'):
        print('nginx not found. Install it with `sudo apt install nginx`.')
        return False
    use_https = simoc_config.use_https
    # remove default site and add simoc_live site
    sites_enabled = pathlib.Path('/etc/nginx/sites-enabled/')
    default = sites_enabled / 'default'
    if default.exists():
        default.unlink()  # remove default site
    if use_https:
        if not shutil.which('openssl'):
            print('openssl not found. Install it with `sudo apt install openssl`.')
            return False
        ssl_dir = pathlib.Path('/etc/nginx/ssl')
        ssl_dir.mkdir(parents=True, exist_ok=True)
        certificate = ssl_dir / 'simoc-sam.crt'
        private_key = ssl_dir / 'simoc-sam.key'
        if not certificate.exists() or not private_key.exists():
            subprocess.run([
                'openssl', 'req', '-x509', '-nodes', '-newkey', 'rsa:2048',
                '-days', '3650', '-keyout', str(private_key),
                '-out', str(certificate), '-subj', f'/CN={HOSTNAME}',
                '-addext', f'subjectAltName=DNS:{HOSTNAME},DNS:{HOSTNAME}.local,DNS:localhost,IP:127.0.0.1',
            ], check=True)
            private_key.chmod(0o600)
            certificate.chmod(0o644)
    simoc_live_tmpl = CONFIGS_DIR / 'simoc_live.tmpl'
    simoc_live = CONFIGS_DIR / 'simoc_live'
    shutil.copy(simoc_live_tmpl, simoc_live)
    dist_dir = simoc_config.simoc_web_dist_dir
    write_template(simoc_live, dict(hostname=HOSTNAME, dist_dir=dist_dir,
                                    api_port=simoc_config.api_port,
                                    sio_port=simoc_config.sio_port,
                                    use_https=use_https))

    simoc_live_link = sites_enabled / 'simoc_live'
    if simoc_live_link.exists() or simoc_live_link.is_symlink():
        simoc_live_link.unlink()
    simoc_live_link.symlink_to(simoc_live)
    if not run(['nginx', '-t']):  # ensure that the config is valid
        return False
    # enable/start/reload nginx
    if not run(['systemctl', 'is-enabled', 'nginx']):
        run(['systemctl', 'enable', 'nginx'])
    if not run(['systemctl', 'is-active', 'nginx']):
        return run(['systemctl', 'start', 'nginx'])
    else:
        return run(['systemctl', 'reload', 'nginx'])  # reload to apply new config

@cmd(category='Frontend', admin=True)
@needs_root
def teardown_nginx():
    """Revert the changes made by the setup-nginx command."""
    stopped = run(['systemctl', 'stop', 'nginx'])
    disabled = run(['systemctl', 'disable', 'nginx'])
    pathlib.Path('/etc/nginx/sites-enabled/simoc_live').unlink(missing_ok=True)
    return stopped and disabled


@cmd(category='Frontend', admin=True)
@needs_root
def setup_flask():
    """Setup a systemd service that runs the Flask API."""
    return setup_systemd_unit('flaskapi')

@cmd(category='Frontend', admin=True)
@needs_root
def teardown_flask():
    """Revert the changes made by the setup-flask command."""
    return teardown_systemd_unit('flaskapi')


@cmd(category='Frontend', admin=True)
@needs_root
def setup_frontend():
    """Copy the frontend to the web dir and set up nginx, Flask API, and sqlwriter."""
    frontend_dir = SIMOC_SAM_DIR / 'frontend'
    dist_dir = simoc_config.simoc_web_dist_dir
    print(f'Copying {frontend_dir} to {dist_dir}...')
    shutil.copytree(frontend_dir, dist_dir, dirs_exist_ok=True)
    sqlwriter_ok = setup_sqlwriter()
    nginx_ok = setup_nginx()
    flask_ok = setup_flask()
    success = sqlwriter_ok and nginx_ok and flask_ok
    if success:
        print(f'\nFrontend available at: http://{HOSTNAME}.local/')
    else:
        print('\nFrontend setup failed; see command output above.')
    return success

@cmd(category='Frontend', admin=True)
@needs_root
def teardown_frontend():
    """Revert the changes made by the setup-frontend command."""
    flask_ok = teardown_flask()
    nginx_ok = teardown_nginx()
    dist_dir = simoc_config.simoc_web_dist_dir
    if dist_dir.exists():
        print(f'Removing {dist_dir}...')
        shutil.rmtree(dist_dir)
    return flask_ok and nginx_ok


@cmd
@needs_venv
def test(test_path=None):
    """Run the tests (pass an optional path or test-id to filter)."""
    cmd = [str(VENV_DIR / 'bin' / 'pytest'), '-v']
    if test_path:
        cmd.append(test_path)
    return run(cmd)


@cmd
@needs_venv
def run_tmux(file='mqtt'):
    """Launch a tmux script (or attach to an existing session)."""
    if run(['tmux', 'has-session', '-t', TMUX_SNAME]):
        return run(['tmux', 'attach-session', '-t', TMUX_SNAME])  # attach to sessions
    else:
        tmux_path = SIMOC_SAM_DIR / 'tmux' / f'{file}.sh'
        return run([str(tmux_path), TMUX_SNAME])  # start new sessions


@cmd(category='Info', admin=True)
@needs_venv
def info():
    """Print host info about the network and devices."""
    import hostinfo
    hostinfo.print_info()
    return True

@cmd(category='Info', admin=True)
@needs_venv
def network_info():
    """Print info about the network (hostname, addresses)."""
    import hostinfo
    hostinfo.print_network_info()
    return True

@cmd(category='Info', admin=True)
@needs_venv
def devices_info():
    """Print info about the connected I2C devices."""
    import hostinfo
    hostinfo.print_devices_info()
    return True

@cmd(category='Info', admin=True)
def services_info():
    """Print status of SIMOC Live services and key system services."""
    import hostinfo
    hostinfo.print_services()
    return True

@cmd
def hosts(target=None):
    """Print info about the other hosts in the network."""
    import netinfo
    netinfo.print_info(target)
    return True


VERNIER_USB_RULES = """\
SUBSYSTEM=="usb", ATTRS{idVendor}=="08f7", MODE="0666"
SUBSYSTEM=="usb_device", ATTRS{idVendor}=="08f7", MODE="0666"
"""
MCP2221_RULE = """\
SUBSYSTEM=="usb", ATTRS{idVendor}=="04d8", ATTR{idProduct}=="00dd", MODE="0666"
"""
USB_RULES_DIR = '/etc/udev/rules.d/'

@cmd
def add_vernier_rules():
    """Add Linux-specific USB rules for Vernier sensors access."""
    vernier_fname = 'vstlibusb.rules'
    with open(vernier_fname, 'w') as f:
        f.write(VERNIER_USB_RULES)
    return run(['sudo', 'mv', vernier_fname, USB_RULES_DIR])

@cmd
def add_mcp_rules():
    """Add Linux-specific USB rules for Adafruit MCP2221 access."""
    mcp_fname = '99-mcp2221.rules'
    with open(mcp_fname, 'w') as f:
        f.write(MCP2221_RULE)
    return run(['sudo', 'mv', mcp_fname, USB_RULES_DIR])

@cmd
def add_usb_rules():
    """Add Linux-specific rules for USB devices access."""
    return add_vernier_rules() and add_mcp_rules()


@cmd
@needs_root
def install_touchscreen():
    """Install the GeeekPi 3.5" LCD touchscreen."""
    repo_name = 'LCD-show'
    repo_url = f'https://github.com/goodtft/{repo_name}.git'
    with tempfile.TemporaryDirectory() as tmpdir_name:
        repo_path = pathlib.Path(tmpdir_name) / repo_name
        script_path = repo_path / 'MHS35-show'
        run(['git', 'clone', repo_url, str(repo_path)])  # clone repo
        os.chdir(repo_path)  # the script creates files in the cwd
        run(['sed', '-i', '-e', '/hdmi_cvt / s/480 320/960 640/',
             str(script_path)])  # update res (also: fbset -xres 960 -yres 640)
        run(['chmod', '-R', '775', str(repo_path)])  # fix permissions
        return run([str(script_path)])  # install the screen and reboot

@cmd
def initial_setup():
    """Perform the initial setup of the Raspberry Pi."""
    print('Setting up passwordless sudo...')
    sudo_ok = setup_passwordless_sudo()
    print('Installing bash aliases...')
    aliases_ok = install_bash_aliases()
    print('Removing empty home dirs...')
    dirs_ok = remove_home_dirs()
    print('Enabling i2c...')
    i2c_ok = enable_i2c()
    print('Setting up locale...')
    locale_ok = setup_locale()
    print('Updating apt packages...')
    apt_ok = update_apt_packages()
    print('Setting up virtualenv...')
    venv_ok = setup_venv()
    print('Initial setup complete.\n\nPlease reboot the system.\n')
    return (sudo_ok and aliases_ok and dirs_ok and i2c_ok and locale_ok and
            apt_ok and venv_ok)

def setup_passwordless_sudo():
    """Allow the user running initial setup to use sudo without a password."""
    username = os.environ.get('SUDO_USER') or getpass.getuser()
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*\$?', username):
        print(f'Invalid username for sudoers entry: {username!r}')
        return False

    sudoers_path = pathlib.Path('/etc/sudoers.d/99-simoc-sam-nopasswd')
    with tempfile.TemporaryDirectory(prefix='simoc-sam-sudoers-') as temp_dir:
        candidate = pathlib.Path(temp_dir) / 'candidate'
        validated = pathlib.Path(temp_dir) / 'validated'
        candidate.write_text(f'{username} ALL=(ALL) NOPASSWD: ALL\n')

        # Stage a root-owned, 0440 copy for visudo to check.
        if not run(['sudo', 'install', '-o', 'root', '-g', 'root', '-m',
                    '0440', str(candidate), str(validated)]):
            return False
        if not run(['sudo', 'visudo', '-c', '-f', str(validated)]):
            return False
        # Publish the drop-in only after it passes validation.
        return run(['sudo', 'install', '-o', 'root', '-g', 'root', '-m',
                    '0440', str(validated), str(sudoers_path)])

def install_bash_aliases():
    """Install the .bash_aliases file in the home dir."""
    fname = 'bash_aliases'
    try:
        (HOME / f'.{fname}').symlink_to(SIMOC_SAM_DIR / fname)
    except FileExistsError:
        print(f'<~/.{fname}> already exists!')
    return True

def remove_home_dirs():
    """Remove unused default directories from the user's home."""
    dirs = ['Bookshelf', 'Desktop', 'Documents', 'Downloads',
            'Music', 'Pictures', 'Public', 'Templates', 'Videos']
    for dir_name in dirs:
        try:
            (HOME / dir_name).rmdir()
        except (FileNotFoundError, OSError):
            pass  # skip missing dirs or dirs that are not empty
    return True

def update_apt_packages():
    """Remove, update, upgrade, and install apt packages."""
    if APT_REMOVE:
        run(['sudo', 'apt', 'remove', '-y'] + APT_REMOVE, check=True)
    run(['sudo', 'apt', 'update'], check=True)
    run(['sudo', 'apt', 'upgrade', '-y'], check=True)
    if APT_INSTALL:
        run(['sudo', 'apt', 'install', '-y'] + APT_INSTALL, check=True)
    run(['sudo', 'apt', 'autoremove', '-y'], check=True)
    run(['sudo', 'apt', 'autoclean'], check=True)
    return True

def raspi_config(cmd, *args):
    """Run raspi-config with the specified command and arguments."""
    return not subprocess.run(['sudo', 'raspi-config', 'nonint', cmd, *args],
                              check=True).returncode

@cmd
def setup_locale(locale='en_US.UTF-8'):
    """Set up the system locale."""
    return raspi_config('do_change_locale', locale)

@cmd
def enable_i2c():
    """Enable i2c using raspi-config."""
    return raspi_config('do_i2c', '0')

def parse_timestamp(timestamp):
    """Parse a timestamp string (ISO format or Unix timestamp)."""
    try:
        return datetime.datetime.fromisoformat(timestamp)
    except ValueError:
        try:
            return datetime.datetime.fromtimestamp(float(timestamp))
        except ValueError as e:
            print(f'Error: Invalid timestamp format: {e}')
            print('Use ISO format (YYYY-MM-DD HH:MM:SS) or Unix timestamp.')
            return

@cmd(category='System', admin=True, args_hint='timestamp (ISO or Unix, no value = now)')
def set_rtc_time(timestamp=None):
    """Set the RTC time to the specified timestamp (ISO or Unix)."""
    dt = parse_timestamp(timestamp) if timestamp else datetime.datetime.now()
    if dt is None:
        return False
    formatted = dt.strftime("%Y-%m-%d %H:%M:%S")
    return (run(['sudo', 'hwclock', '--set', '--date', formatted]) and
            run(['timedatectl', 'status']))

@cmd(category='Devices', admin=True)
@needs_root
def setup_rtc():
    """Setup PCF8523 RTC by adding dtoverlay to config.txt."""
    if not RPI_CONFIG.exists():
        print(f'{RPI_CONFIG} not found. Are you on a Raspberry Pi?')
        return False
    overlay_line = 'dtoverlay=i2c-rtc,pcf8523'
    # check if the overlay line already exists (uncommented)
    with open(RPI_CONFIG) as f:
        for line in f:
            stripped = line.strip()
            if stripped == overlay_line or stripped.startswith(overlay_line + ' '):
                print(f'RTC already configured in {RPI_CONFIG}')
                return True
    # add the overlay line
    with open(RPI_CONFIG, 'a') as f:
        f.write(f'\n# PCF8523 RTC support\n{overlay_line}\n')
    print(f'RTC overlay added to {RPI_CONFIG}')
    print('\nRTC setup complete. Reboot for changes to take effect.')
    print('After reboot, use the `set-rtc-time` command to set the RTC time.')
    return True

@cmd(category='Devices', admin=True)
@needs_root
def teardown_rtc():
    """Revert the changes made by the setup-rtc command."""
    overlay_line = 'dtoverlay=i2c-rtc,pcf8523'
    new_lines = []
    found = False
    with open(RPI_CONFIG) as f:
        for line in f:
            if overlay_line in line or '# PCF8523 RTC support' in line:
                found = True
                continue  # skip lines related to RTC overlay
            new_lines.append(line)
    if not found:
        print(f'RTC overlay not found in {RPI_CONFIG}')
        return False
    RPI_CONFIG.write_text(''.join(new_lines))
    print(f'Removed RTC overlay from {RPI_CONFIG}')
    print('Reboot for changes to take effect.')
    return True


def write_default_config(config_path):
    """Write a fresh config template (all settings commented out) to config_path."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(simoc_config.generate_config())


@cmd(category='Power', admin=True)
@needs_root
def reboot():
    """Reboot the system."""
    return run(['systemctl', 'reboot'])

@cmd(category='Power', admin=True)
@needs_root
def shutdown():
    """Shut down (power off) the system."""
    return run(['systemctl', 'poweroff'])


@cmd
def config(key=None, value=None, *, path=False, create=False, clean=False,
           edit=False, defaults=False, reset=False):
    """Get or set a SIMOC Live configuration value.

    sam config --path           print the path to the config file
    sam config --create         create the user config file (all defaults commented out)
    sam config --clean          remove the user config file
    sam config --edit           open config file in $EDITOR
    sam config --defaults       show all default values
    sam config                  list all current values
    sam config KEY              show current value of KEY
    sam config KEY VALUE        set KEY to VALUE
    sam config KEY --reset      reset KEY to its default

    List values are comma-separated, e.g.: sam config sensors scd30,bme688
    Key names accept hyphens or underscores, e.g.: mqtt-port / mqtt_port
    """
    flags = {'path': path, 'create': create, 'clean': clean,
             'edit': edit, 'defaults': defaults, 'reset': reset}
    active = [f'--{name}' for name, on in flags.items() if on]
    if len(active) > 1:
        sys.exit(f'Error: {" and ".join(active)} cannot be used together.')
    if reset:
        if key is None or value is not None:
            sys.exit('Error: --reset requires a key and no value.')
    elif active and (key is not None or value is not None):
        sys.exit(f'Error: {active[0]} cannot be combined with a key or value.')
    config_path = simoc_config.config_path()
    if path:
        print(config_path)
        return True
    if create:
        if config_path.exists():
            print(f'Config file already exists: {config_path}')
            return True
        write_default_config(config_path)
        print(f'Created: {config_path}')
        return True
    if clean:
        if config_path.exists():
            config_path.unlink()
            print(f'Removed: {config_path}')
            if not any(config_path.parent.iterdir()):
                config_path.parent.rmdir()  # remove parent directory if empty
        else:
            print('No user config file found.')
        return True
    if edit:
        if not config_path.exists():
            write_default_config(config_path)
        editor = shlex.split(os.environ.get('EDITOR', 'nano'))
        while True:
            subprocess.run([*editor, str(config_path)])
            try:
                print('Validating config...')
                simoc_config.get_config()  # called to validate the config
            except simoc_config.InvalidConfig as exc:
                print(f'Warning: {exc}')
                input('Press Enter to fix it in the editor (Ctrl-C to abort)...')
            else:
                print('Config is valid.')
                break
        return True
    schema = simoc_config.get_schema()
    if defaults:
        simoc_config.print_defaults(schema)
        return True
    if key is not None:
        key = key.replace('-', '_')   # accept both var-name and var_name
        if key not in schema:
            print(f'Error: unknown config key: {key!r}')
            print('Run `sam config` to see all available keys.')
            return False
    try:
        if key is None or reset or value is None:
            user_overrides = simoc_config.read_user_overrides()
        if key is None:
            simoc_config.print_all(schema, user_overrides)
            return True
        if reset:
            if key in user_overrides:
                simoc_config.reset_config_value(key)
                default = simoc_config.format_value(schema[key]['default'])
                print(f'Reset {key} to default: {default}')
            else:
                print(f'{key} is already at its default value.')
            return True
        if value is None:
            simoc_config.print_one(key, schema, user_overrides)
            return True
        parsed = simoc_config.parse_value(value, schema[key])
        simoc_config.update_config_values({key: parsed})
        print(f'{key} = {simoc_config.format_value(parsed)}')
        for related in simoc_config.RELATED_COMMANDS.get(key, ()):
            print(f'  To apply: sam {related}')
        return True
    except (simoc_config.InvalidConfig, ValueError, TypeError) as exc:
        print(f'Error: {exc}')
        return False


def create_parser():
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        description="Setup and run SIMOC Live.",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest='cmd', required=True, metavar='COMMAND')
    def param_type(default):
        """Return a function that converts from str to type(default)."""
        if default is None or default is inspect.Parameter.empty:
            return {}  # no type conversion needed
        if isinstance(default, bool):
            return {'type': lambda v: v.lower() in ('true', '1', 'yes', 'on')}
        return {'type': type(default)}
    for cmd_name, func in COMMANDS.items():
        # Create a subparser for each command
        subparser = subparsers.add_parser(
            cmd_name.replace('_', '-'),
            help=func.__doc__,
            description=func.__doc__,
            formatter_class=argparse.RawTextHelpFormatter,
        )
        # Add cmd arguments based on the function signature
        for param_name, param in func.params.items():
            flag = f'--{param_name.replace("_", "-")}'
            if param.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD:
                if param.default is inspect.Parameter.empty:
                    # Required positional params: add them as positional only
                    subparser.add_argument(param_name, metavar=param_name)
                else:
                    # Optional params: add as positional and --args
                    type_kw = param_type(param.default)
                    subparser.add_argument(param_name, metavar=param_name, nargs='?',
                                           default=argparse.SUPPRESS, **type_kw)
                    subparser.add_argument(flag, dest=param_name, help=argparse.SUPPRESS,
                                           default=param.default, **type_kw)
            elif param.kind == inspect.Parameter.KEYWORD_ONLY:
                if param.default is inspect.Parameter.empty:
                    raise TypeError(f'Command {cmd_name!r}: keyword-only parameter '
                                    f'{param_name!r} must have a default value')
                if isinstance(param.default, bool) and param.default is False:
                    # False-default booleans: bare --flag enables (store_true).
                    subparser.add_argument(flag, dest=param_name,
                                           action='store_true', default=False)
                else:
                    # All other keyword-only params, including True-default booleans
                    # which still accept --flag=true / --flag=false values.
                    subparser.add_argument(flag, dest=param_name,
                                           default=argparse.SUPPRESS,
                                           **param_type(param.default))
            else:
                raise TypeError(f'Unsupported parameter kind for {cmd_name}: '
                                f'{param.kind}')
    return parser


def main():
    """Main entry point for the script."""
    parser = create_parser()
    args = parser.parse_args()
    func = COMMANDS[args.cmd.replace('-', '_')]
    call_kwargs = {k: v for k, v in vars(args).items() if k in func.params}
    call_args = [call_kwargs.pop(name) for name, param in func.params.items()
                 if param.default is inspect.Parameter.empty]
    try:
        return func(*call_args, **call_kwargs)
    except KeyboardInterrupt:
        print('Aborted.')
        return False
    except Exception as exc:
        print(exc)
        return False


if __name__ == '__main__':
    sys.exit(not main())
