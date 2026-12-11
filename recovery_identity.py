"""Identify recovery devices by their pinned CA, not by their current address."""
import hashlib
import os
import ssl
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter


class DeviceCAAdapter(HTTPAdapter):
    """Verify the TLS chain against the dedicated device CA rather than DNS names.

    Each CA is pinned and identified by its fingerprint. This permits the same Pi
    to be reached using multiple addresses while still rejecting other devices.
    """
    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        kwargs['assert_hostname'] = False
        return super().init_poolmanager(connections, maxsize, block=block, **kwargs)


def verified_request(method, url, profile, timeout=5):
    # Never use verify=False: TLS chain validation against the dedicated CA remains enabled.
    if not url.startswith('https://'):
        raise ValueError('Recovery requires HTTPS')
    with requests.Session() as session:
        session.trust_env = False
        session.mount('https://', DeviceCAAdapter())
        return session.request(method, url, cert=(profile['client_cert'], profile['client_key']),
                               verify=profile['server_ca'], timeout=timeout, allow_redirects=False)


def ca_fingerprint(path):
    with open(path, encoding='ascii') as stream:
        pem = stream.read()
    if pem.count('-----BEGIN CERTIFICATE-----') != 1 or pem.count('-----END CERTIFICATE-----') != 1:
        raise ValueError('Expected exactly one dedicated device CA certificate')
    ssl.create_default_context(cadata=pem)
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def collect_profiles(config, hosts):
    candidates = list(config.get('recovery_devices') or [])
    for host in hosts:
        if host.get('recovery'):
            candidates.append(dict(host['recovery'], device_name=host.get('label', 'Previously configured Pi')))
    profiles, seen = [], set()
    for item in candidates:
        try:
            for key in ('server_ca', 'client_cert', 'client_key'):
                if not os.path.isfile(item[key]):
                    raise ValueError('Missing certificate file')
            device_id = ca_fingerprint(item['server_ca'])
            if item.get('device_id') and item['device_id'] != device_id:
                raise ValueError('Certificate does not match stored device identity')
            ssl.create_default_context().load_cert_chain(item['client_cert'], item['client_key'])
            if device_id not in seen:
                profiles.append(dict(item, device_id=device_id))
                seen.add(device_id)
        except (KeyError, OSError, ValueError, UnicodeError, ssl.SSLError):
            continue
    return profiles


def identify(host, profiles, timeout=3):
    if not profiles:
        return None, 'No valid recovery device certificates are configured.'
    errors = []
    for profile in profiles:
        try:
            port = urlsplit(profile.get('url', '')).port or 8767
            endpoint = f'https://{host}:{port}'
            response = verified_request('GET', endpoint + '/health', profile, timeout=timeout)
            if response.status_code != 204:
                raise ValueError(f'HTTP {response.status_code}')
            return dict(profile, url=endpoint + '/reboot'), ''
        except (requests.RequestException, OSError, ValueError) as exc:
            errors.append(type(exc).__name__ + ': ' + str(exc))
    return None, 'No known device could be verified. ' + (errors[-1] if errors else '')
