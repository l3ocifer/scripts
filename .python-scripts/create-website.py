#!/usr/bin/env python3
# File: create-website.py
#
# Creates a static website (S3 + CloudFront + ACM + Route 53) for a domain
# registered in the current AWS account, in a new repo ~/git/websites/<repo>.
#
# Forgejo is the home of the code and GitHub is only an offsite backup
# (homelab docs/github-footprint.md):
#   - the repo is created on Forgejo (leo/<repo>, private) and is `origin`;
#   - a private GitHub copy is created as the target of a Forgejo push mirror,
#     added as the `github` remote (never pushed to by hand), with GitHub
#     Actions turned off;
#   - the template comes from Forgejo (leo/aws-s3-cdn-acm-website).
# Without a Forgejo token it stops; it never falls back to GitHub-primary.
#
# Tokens: FORGEJO_TOKEN and GITHUB_ACCESS_TOKEN come from the environment or,
# when missing, from Vaultwarden (`~/.scripts/homelab-vw-env.sh core`, which
# asks for the vault password on the terminal unless BW_SESSION is set). The
# push mirror uses FORGEJO_GH_MIRROR_PAT, else GITHUB_ACCESS_TOKEN. Tokens stay
# in this process: they are never put in a command line, a URL or a child's
# environment.
#
# Options: --no-github (Forgejo only, no offsite mirror).
# Env: DOMAIN_NAME (skips the prompt), FORGEJO_URL, FORGEJO_OWNER,
#      FORGEJO_SSH_FETCH_HOST, FORGEJO_SSH_PUSH_HOST, WEBSITE_TEMPLATE_URL.

import os
import logging
import sys
import subprocess
import shutil
import atexit
import venv
import argparse
import json
import urllib.request
import urllib.error

# Set up logging
logging.basicConfig(level=logging.INFO)

FORGEJO_URL = os.getenv('FORGEJO_URL', 'https://git.leopaska.xyz').rstrip('/')
FORGEJO_OWNER = os.getenv('FORGEJO_OWNER', 'leo')
# Forgejo SSH goes through the Cloudflare TCP tunnel: scp-style git@host to
# fetch, ssh://git@git-ssh.host to push (same scheme as ~/.scripts/create-repo.sh).
FORGEJO_SSH_FETCH_HOST = os.getenv('FORGEJO_SSH_FETCH_HOST', 'git.leopaska.xyz')
FORGEJO_SSH_PUSH_HOST = os.getenv('FORGEJO_SSH_PUSH_HOST', 'git-ssh.leopaska.xyz')
GITHUB_USER = os.getenv('GITHUB_USERNAME', 'l3ocifer')
TEMPLATE_REPO_URL = os.getenv(
    'WEBSITE_TEMPLATE_URL',
    f'git@{FORGEJO_SSH_FETCH_HOST}:{FORGEJO_OWNER}/aws-s3-cdn-acm-website.git')
DEFAULT_BRANCH = 'master'  # the template and update_site.sh use master

def create_venv():
    venv_path = os.path.expanduser('~/.website_creator_venv')
    if not os.path.exists(venv_path):
        logging.info(f"Creating virtual environment at {venv_path}")
        try:
            # Create venv without pip first
            venv.create(venv_path, with_pip=False)

            # Get the Python executable path in the new venv
            if sys.platform == 'win32':
                python_path = os.path.join(venv_path, 'Scripts', 'python.exe')
            else:
                python_path = os.path.join(venv_path, 'bin', 'python')

            # Install pip using get-pip.py
            subprocess.run(['curl', 'https://bootstrap.pypa.io/get-pip.py', '-o', 'get-pip.py'], check=True)
            subprocess.run([python_path, 'get-pip.py'], check=True)
            os.remove('get-pip.py')

            # Update pip to latest version
            subprocess.run([os.path.join(os.path.dirname(python_path), 'pip'), 'install', '--upgrade', 'pip'], check=True)
        except Exception as e:
            logging.error(f"Failed to create virtual environment: {str(e)}")
            if os.path.exists(venv_path):
                shutil.rmtree(venv_path)
            raise
    return venv_path

def install_dependencies(pip_executable):
    required_packages = [
        'requests',
        'python-dotenv',
        'boto3>=1.34.0',  # Ensure latest stable version with CloudFront support
        'botocore>=1.34.0'
    ]
    for package in required_packages:
        subprocess.run([pip_executable, 'install', package], check=True)

def cleanup_venv(venv_path):
    if os.path.exists(venv_path):
        logging.info(f"Cleaning up virtual environment at {venv_path}")
        shutil.rmtree(venv_path)

def sanitize_domain_name(domain_name):
    """Sanitize the domain name to create a repo name."""
    # Replace periods before the TLD with underscores
    parts = domain_name.rsplit('.', 1)
    if len(parts) == 2:
        domain_part, tld = parts
        sanitized_domain = domain_part.replace('.', '_')
        repo_name = f"{sanitized_domain}_{tld}"
    else:
        repo_name = domain_name
    # Remove any remaining periods
    repo_name = repo_name.replace('.', '_')
    return repo_name

# ---------- tokens ----------

def load_tokens():
    """Return (forgejo_token, github_token, mirror_pat), reading Vaultwarden
    for whatever the environment lacks. Values never enter os.environ."""
    forgejo = os.getenv('FORGEJO_TOKEN', '')
    github = os.getenv('GITHUB_ACCESS_TOKEN', '')
    helper = os.path.expanduser('~/.scripts/homelab-vw-env.sh')
    if (not forgejo or not github) and os.path.exists(helper):
        logging.info("Loading FORGEJO_TOKEN / GITHUB_ACCESS_TOKEN from Vaultwarden "
                     "(it asks for the vault password unless BW_SESSION is set)...")
        # The helper prints `export NAME=...` lines; evaluate them in a child
        # shell and hand the two values back over a pipe, NUL-separated.
        script = ('eval "$(bash "$0" core)" || exit 1; '
                  'printf "%s\\0%s\\0" "${FORGEJO_TOKEN:-}" "${GITHUB_ACCESS_TOKEN:-}"')
        result = subprocess.run(['bash', '-c', script, helper], stdout=subprocess.PIPE)
        if result.returncode == 0:
            values = result.stdout.decode('utf-8').split('\0')
            forgejo = forgejo or (values[0] if len(values) > 0 else '')
            github = github or (values[1] if len(values) > 1 else '')
        else:
            logging.warning("Could not read Vaultwarden.")
    mirror = os.getenv('FORGEJO_GH_MIRROR_PAT', '') or github
    return forgejo, github, mirror

# ---------- HTTP ----------

def api(method, url, token, body=None):
    """Call a JSON API; return (status, parsed body or text)."""
    headers = {'Authorization': f'token {token}', 'Accept': 'application/json',
               'User-Agent': 'create-website'}
    data = None
    if body is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(body).encode('utf-8')
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = response.read().decode('utf-8')
            status = response.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8')
        status = e.code
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw

# ---------- Forgejo (origin) ----------

def create_forgejo_repo(repo_name, token):
    """Create the private Forgejo repo that is the site's origin."""
    status, body = api('POST', f'{FORGEJO_URL}/api/v1/user/repos', token, {
        'name': repo_name,
        'private': True,
        'auto_init': False,
        'default_branch': DEFAULT_BRANCH,
    })
    if status in (200, 201):
        logging.info(f"Created Forgejo repository {FORGEJO_OWNER}/{repo_name}.")
    elif status == 409:
        logging.info(f"Forgejo repository {FORGEJO_OWNER}/{repo_name} already exists.")
    else:
        logging.error(f"Failed to create Forgejo repository: {status} {body}")
        sys.exit(1)

def add_push_mirror(repo_name, gh_owner, token, mirror_pat):
    """Have Forgejo push every commit to the GitHub copy."""
    base = f'{FORGEJO_URL}/api/v1/repos/{FORGEJO_OWNER}/{repo_name}'
    target = f'https://github.com/{gh_owner}/{repo_name}.git'
    status, mirrors = api('GET', f'{base}/push_mirrors', token)
    if status == 200 and any(m.get('remote_address') == target for m in mirrors or []):
        logging.info("Forgejo push mirror to GitHub already configured.")
    else:
        status, body = api('POST', f'{base}/push_mirrors', token, {
            'remote_address': target,
            'remote_username': gh_owner,
            'remote_password': mirror_pat,
            'interval': '8h0m0s',
            'sync_on_commit': True,
        })
        if status not in (200, 201):
            logging.warning(f"Could not add the push mirror ({status} {body}); "
                            f"add it in Forgejo: Settings -> Repository -> Mirror settings.")
            return
        logging.info(f"Forgejo push mirror -> {target} configured.")
    api('POST', f'{base}/push_mirrors-sync', token)

# ---------- GitHub (offsite mirror only) ----------

def create_github_mirror_repo(repo_name, token, org_name=None):
    """Create the private GitHub copy that only the push mirror writes to."""
    api_url = (f'https://api.github.com/orgs/{org_name}/repos' if org_name
               else 'https://api.github.com/user/repos')
    status, body = api('POST', api_url, token, {
        'name': repo_name,
        'private': True,
        'auto_init': False,
        'description': f'Mirror of {FORGEJO_URL}/{FORGEJO_OWNER}/{repo_name} (do not push here)',
    })
    if status == 201:
        logging.info(f"Created GitHub mirror repository '{repo_name}'.")
    elif status == 422 and 'already exists' in json.dumps(body):
        logging.info(f"GitHub repository '{repo_name}' already exists.")
    else:
        logging.error(f"Failed to create GitHub repository '{repo_name}': {status} {body}")
        return False
    owner = org_name or GITHUB_USER
    # Forgejo Actions is the only CI; a mirror never runs GitHub Actions.
    status, _ = api('PUT', f'https://api.github.com/repos/{owner}/{repo_name}/actions/permissions',
                    token, {'enabled': False})
    if status == 204:
        logging.info("GitHub Actions turned off on the mirror.")
    else:
        logging.warning(f"Could not turn off GitHub Actions on the mirror ({status}).")
    return True

def github_is_behind(repo_dir):
    """True when the GitHub copy holds commits the local branch lacks, so a
    mirror push would overwrite them."""
    ls = subprocess.run(['git', 'ls-remote', 'github', f'refs/heads/{DEFAULT_BRANCH}'],
                        cwd=repo_dir, capture_output=True, text=True)
    sha = ls.stdout.split()[0] if ls.returncode == 0 and ls.stdout.strip() else ''
    if not sha:
        return False
    subprocess.run(['git', 'fetch', '-q', 'github'], cwd=repo_dir, check=False)
    ancestor = subprocess.run(['git', 'merge-base', '--is-ancestor', sha, 'HEAD'], cwd=repo_dir)
    return ancestor.returncode != 0

# ---------- local repo ----------

def get_last_domain():
    domain_file = os.path.expanduser('~/.last_website_domain')
    if os.path.exists(domain_file):
        with open(domain_file, 'r') as f:
            return f.read().strip()
    return None

def save_last_domain(domain):
    domain_file = os.path.expanduser('~/.last_website_domain')
    with open(domain_file, 'w') as f:
        f.write(domain)

def get_last_org():
    org_file = os.path.expanduser('~/.last_github_org')
    if os.path.exists(org_file):
        with open(org_file, 'r') as f:
            return f.read().strip()
    return None

def save_last_org(org_name):
    org_file = os.path.expanduser('~/.last_github_org')
    with open(org_file, 'w') as f:
        f.write(org_name)

def set_remote(repo_dir, name, fetch_url, push_url=None):
    run = lambda *a: subprocess.run(['git', *a], cwd=repo_dir, check=False, capture_output=True)
    if run('remote', 'get-url', name).returncode == 0:
        run('remote', 'set-url', name, fetch_url)
    else:
        run('remote', 'add', name, fetch_url)
    if push_url:
        run('remote', 'set-url', '--push', name, push_url)

def setup_local_repo(repo_name, github_owner=None):
    """Clone the template, then point origin at Forgejo and github at the mirror."""
    repo_dir = os.path.expanduser(f'~/git/websites/{repo_name}')
    os.makedirs(repo_dir, exist_ok=True)

    # Initialize new repository if not already initialized
    if not os.path.exists(os.path.join(repo_dir, '.git')):
        subprocess.run(['git', 'init', '-b', DEFAULT_BRANCH], cwd=repo_dir, check=True)
        is_new_repo = True
    else:
        is_new_repo = False

    set_remote(repo_dir, 'upstream-template', TEMPLATE_REPO_URL)
    subprocess.run(['git', 'fetch', 'upstream-template'], cwd=repo_dir, check=True)

    # Only perform initial setup for new repositories
    if is_new_repo:
        try:
            subprocess.run(['git', 'checkout', f'upstream-template/{DEFAULT_BRANCH}', '.'], cwd=repo_dir, check=True)
            subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True)
            subprocess.run(['git', 'commit', '-m', "Initial commit from template"], cwd=repo_dir, check=True)
        except subprocess.CalledProcessError as e:
            logging.error(f"Failed to set up repository: {str(e)}")
            raise

    fj_slug = f'{FORGEJO_OWNER}/{repo_name}'
    set_remote(repo_dir, 'origin',
               f'git@{FORGEJO_SSH_FETCH_HOST}:{fj_slug}.git',
               f'ssh://git@{FORGEJO_SSH_PUSH_HOST}/{fj_slug}.git')
    if github_owner:
        set_remote(repo_dir, 'github', f'git@github.com:{github_owner}/{repo_name}.git')
        subprocess.run(['git', 'config', 'remote.github.skipFetchAll', 'true'], cwd=repo_dir, check=False)

    push = subprocess.run(['git', 'push', '-u', 'origin', DEFAULT_BRANCH], cwd=repo_dir)
    if push.returncode != 0:
        logging.warning(f"Push to Forgejo failed; push {DEFAULT_BRANCH} to origin by hand.")
    return repo_dir

def get_terraform_variable(var_name):
    try:
        output = subprocess.check_output(['terraform', 'output', '-raw', var_name], cwd='terraform')
        return output.decode('utf-8').strip()
    except subprocess.CalledProcessError:
        return None

def main():
    """Entry point for creating a new website."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--venv-activated', action='store_true', help='Indicates the script is running inside the virtual environment')
    parser.add_argument('--no-github', action='store_true', help='Forgejo only: no GitHub mirror')
    args = parser.parse_args()

    if not args.venv_activated:
        venv_path = create_venv()
        atexit.register(cleanup_venv, venv_path)
        try:
            pip_executable = os.path.join(venv_path, 'bin', 'pip') if sys.platform != 'win32' else os.path.join(venv_path, 'Scripts', 'pip')
            install_dependencies(pip_executable)
            python_executable = os.path.join(venv_path, 'bin', 'python') if sys.platform != 'win32' else os.path.join(venv_path, 'Scripts', 'python')
            logging.info("Re-invoking script inside virtual environment...")
            subprocess.run([python_executable, *sys.argv, '--venv-activated'], check=True)
        except Exception as e:
            logging.error(f"An error occurred during setup: {str(e)}")
            raise
        finally:
            cleanup_venv(venv_path)
        sys.exit(0)

    from dotenv import load_dotenv
    if os.path.exists('.env'):
        load_dotenv()

    last_domain = get_last_domain()
    domain_name = os.getenv('DOMAIN_NAME') or input(f"Enter the domain name (last used: {last_domain}): ") or last_domain
    if not domain_name or domain_name.isspace():
        raise ValueError("Domain name cannot be empty or whitespace.")
    domain_name = domain_name.strip()
    save_last_domain(domain_name)

    repo_name = sanitize_domain_name(domain_name)
    os.environ['DOMAIN_NAME'] = domain_name
    os.environ['REPO_NAME'] = repo_name

    forgejo_token, github_token, mirror_pat = load_tokens()
    if not forgejo_token:
        logging.error("FORGEJO_TOKEN is not set and could not be read from Vaultwarden "
                      "('Forgejo API Token (leo)'). Forgejo is the origin for every site; "
                      "unlock the vault (eval \"$(vw-env core)\") and run again.")
        sys.exit(1)
    create_forgejo_repo(repo_name, forgejo_token)

    github_owner = None
    if not args.no_github:
        last_org = get_last_org()
        use_org = input(f"Put the GitHub mirror under an organization? (y/n, default: n): ").strip().lower() == 'y'
        org_name = None
        if use_org:
            org_name = input(f"Enter the organization name (last used: {last_org}): ").strip() or last_org
            if not org_name:
                raise ValueError("Organization name must be provided.")
            save_last_org(org_name)
        if not github_token:
            logging.warning("No GITHUB_ACCESS_TOKEN: continuing without the GitHub mirror.")
        elif create_github_mirror_repo(repo_name, github_token, org_name):
            github_owner = org_name or GITHUB_USER

    repo_path = setup_local_repo(repo_name, github_owner)

    if github_owner:
        if github_is_behind(repo_path):
            logging.warning(f"github.com/{github_owner}/{repo_name} has commits the local repo lacks; "
                            "not adding the push mirror, which would overwrite them.")
        elif mirror_pat:
            add_push_mirror(repo_name, github_owner, forgejo_token, mirror_pat)

    os.chdir(repo_path)

    logging.info("Starting main setup process...")
    sys.path.append(os.getcwd())
    scripts_dir = os.path.join(os.getcwd(), 'scripts')
    sys.path.append(scripts_dir)
    os.environ['PYTHONPATH'] = f"{scripts_dir}:{os.environ.get('PYTHONPATH', '')}"

    venv_python = sys.executable
    subprocess.run([venv_python, '-m', 'scripts.main'], check=True, env=os.environ)

    logging.info(f"Website setup complete for {domain_name}")
    logging.info(f"Repository: {FORGEJO_URL}/{FORGEJO_OWNER}/{repo_name}"
                 + (f" (mirrored to github.com/{github_owner}/{repo_name})" if github_owner else ""))

if __name__ == "__main__":
    main()
