"""Importing Google Drive files into the SOP attachment library.

The browser does the picking: Google Identity Services hands the page a
short-lived ``drive.readonly`` access token, the Google Picker returns the ids
of the chosen files, and this module fetches their bytes so the attachment
routes can store them exactly like a file uploaded from a disk.

The access token is never persisted. It arrives with the request, is used for
that request's downloads and is dropped — there is no refresh token, no stored
credential, and nothing about Drive is kept beyond the copied file itself.

An import is a *copy*, taken at that moment: editing the document in Drive
afterwards does not change the attachment. That is deliberate on a quality
platform, where an approved SOP must not have its annexes mutate underneath it.

Configuration is per brand, read from the environment as
``<BRAND>_GOOGLEDRIVE_API_KEY`` and ``<BRAND>_GOOGLEDRIVE_APP_ID``:

    SABLESIENNE_GOOGLEDRIVE_API_KEY   browser API key, restricted to the brand's
                                      host — the Picker's "developer key"
    SABLESIENNE_GOOGLEDRIVE_APP_ID    the Google Cloud project *number*
                                      (optional; lets the Picker show files the
                                      app itself created)

Per brand and not global, because a Picker developer key only works together
with an OAuth client from the same Google Cloud project, and each brand has its
own client (brands.py PROVIDERS). The OAuth client id itself is the brand's
existing Sign-in-with-Google one — nothing new to create.

The names are brand-first to match the deployment's secret store; they reach the
pod through SOPS_SECRETS_JSON, and local development through .env.
"""
import os

import requests
from flask import current_app

DRIVE_API = 'https://www.googleapis.com/drive/v3'
SCOPE = 'https://www.googleapis.com/auth/drive.readonly'

# Guard rails: WeasyPrint and the pod's memory both suffer from very large
# attachments, and a mis-click in the Picker should not pull in a whole folder.
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES = 25
TIMEOUT = 30

# Google-native documents have no bytes to download — they are exported. Keyed
# by Drive mime type: (export mime type, extension).
EXPORT_FORMATS = {
    'application/vnd.google-apps.document': ('application/pdf', 'pdf'),
    'application/vnd.google-apps.presentation': ('application/pdf', 'pdf'),
    'application/vnd.google-apps.drawing': ('application/pdf', 'pdf'),
    'application/vnd.google-apps.spreadsheet': (
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'xlsx'),
}


class DriveError(Exception):
    """A single file could not be imported. The message is shown to the user,
    so it names the file and says what went wrong."""


def _setting(brand, key):
    """<BRAND>_GOOGLEDRIVE_<KEY> from the environment, or None."""
    name = f"{(brand or '').upper().replace('-', '_')}_GOOGLEDRIVE_{key.upper()}"
    value = os.environ.get(name)
    return value.strip() if value else None


def picker_config(brand):
    """What the page needs to open the Picker, or None when Drive import is not
    configured for this brand — in which case the button simply does not
    appear, rather than failing on click."""
    from brands import PROVIDERS, provider_for_brand
    api_key = _setting(brand, 'api_key')
    oauth = current_app.config.get(PROVIDERS.get(provider_for_brand(brand)), {}) or {}
    client_id = oauth.get('client_id')
    if not (api_key and client_id):
        return None
    return {'api_key': api_key, 'client_id': client_id,
            'app_id': _checked_app_id(brand, client_id), 'scope': SCOPE}


def _checked_app_id(brand, client_id):
    """The configured project number, dropped when it does not belong to the
    same Google Cloud project as the OAuth client.

    A Picker developer key and the OAuth client have to come from one project,
    and the project number is the part of the client id before the hyphen — so a
    mismatch here means the API key is from the wrong project too, which the
    Picker rejects. Passing a wrong appId is worse than passing none, so it is
    dropped and logged rather than sent."""
    app_id = _setting(brand, 'app_id')
    if not app_id:
        return ''
    project = (client_id or '').split('-', 1)[0]
    if project and app_id != project:
        current_app.logger.warning(
            f'Drive import ({brand}): {brand.upper()}_GOOGLEDRIVE_APP_ID is '
            f'{app_id} but the sign-in OAuth client belongs to project '
            f'{project}. The API key must be created in project {project} and '
            f'APP_ID set to it, otherwise the Picker refuses the key.')
        return ''
    return app_id


def _get(path, token, params=None, stream=False):
    resp = requests.get(f'{DRIVE_API}{path}',
                        headers={'Authorization': f'Bearer {token}'},
                        params=params or {}, timeout=TIMEOUT, stream=stream)
    if resp.status_code in (401, 403):
        raise DriveError('accès Google Drive refusé ou expiré — relancez '
                         'l\'import pour vous reconnecter')
    if resp.status_code == 404:
        raise DriveError('fichier introuvable dans Drive')
    if not resp.ok:
        raise DriveError(f'Google Drive a répondu {resp.status_code}')
    return resp


def _download(path, token, params):
    """Read a response body, refusing to buffer more than MAX_FILE_BYTES.
    Exported Google docs announce no size up front, so the cap is enforced here
    rather than from the metadata alone."""
    resp = _get(path, token, params, stream=True)
    chunks, total = [], 0
    for chunk in resp.iter_content(chunk_size=256 * 1024):
        total += len(chunk)
        if total > MAX_FILE_BYTES:
            raise DriveError(f'fichier trop volumineux '
                             f'(limite {MAX_FILE_BYTES // (1024 * 1024)} Mo)')
        chunks.append(chunk)
    return b''.join(chunks)


def fetch(file_id, token):
    """(filename, content_type, bytes) for one Drive file id.

    Google-native documents are exported (Docs/Slides/Drawings to PDF, Sheets to
    xlsx) and get the matching extension appended; anything else is downloaded
    as-is. Raises DriveError with a user-facing message."""
    meta = _get(f'/files/{file_id}', token,
                {'fields': 'name,mimeType,size',
                 'supportsAllDrives': 'true'}).json()
    name = meta.get('name') or file_id
    mime = meta.get('mimeType') or ''
    try:
        size = int(meta.get('size') or 0)
    except (TypeError, ValueError):
        size = 0
    if size > MAX_FILE_BYTES:
        raise DriveError(f'{name} : fichier trop volumineux '
                         f'(limite {MAX_FILE_BYTES // (1024 * 1024)} Mo)')

    if mime.startswith('application/vnd.google-apps.'):
        export = EXPORT_FORMATS.get(mime)
        if not export:
            raise DriveError(f'{name} : ce type de fichier Google ne peut pas '
                             'être exporté (formulaire, carte…)')
        export_mime, ext = export
        data = _download(f'/files/{file_id}/export', token,
                         {'mimeType': export_mime})
        if not name.lower().endswith(f'.{ext}'):
            name = f'{name}.{ext}'
        return name, export_mime, data

    data = _download(f'/files/{file_id}', token,
                     {'alt': 'media', 'supportsAllDrives': 'true'})
    return name, mime or 'application/octet-stream', data


# Google's error reasons for an API key, in the words of the person who has to
# fix it in the Google Cloud console.
_KEY_REASONS = {
    'API_KEY_INVALID': "Google ne reconnaît pas cette clé API (supprimée, "
                       "régénérée ou mal copiée) : créez-en une et mettez à "
                       "jour le secret.",
    'API_KEY_HTTP_REFERRER_BLOCKED': "La clé refuse ce site : ajoutez {origin}/* "
                                     "à ses restrictions « Sites web ».",
    'API_KEY_SERVICE_BLOCKED': "La clé est restreinte à d'autres API : "
                               "autorisez Google Drive API et Google Picker API.",
    'ACCESS_DENIED': "Google refuse la clé pour ce site ou cette API : vérifiez "
                     "que {origin}/* figure dans ses restrictions « Sites web » "
                     "et que Google Drive API est autorisée.",
    'SERVICE_DISABLED': "Google Drive API n'est pas activée dans le projet "
                        "{project} de la clé.",
}


def diagnose(brand, origin):
    """Check Drive import's configuration for a brand, without a user token.

    Returns a list of {label, ok, detail}. The key is probed server-side with
    the page's origin as Referer, which is what Google checks for a key
    restricted to websites. Drive's files.list needs a user, so a *valid* key
    gets a 401 "login required" — that is the success case here; an invalid,
    blocked or wrongly-scoped key gets a 400/403 naming the reason."""
    from brands import PROVIDERS, provider_for_brand
    checks = []

    def add(label, ok, detail=''):
        checks.append({'label': label, 'ok': ok, 'detail': detail})

    prefix = (brand or '').upper().replace('-', '_')
    api_key = _setting(brand, 'api_key')
    oauth = current_app.config.get(PROVIDERS.get(provider_for_brand(brand)), {}) or {}
    client_id = oauth.get('client_id')
    project = (client_id or '').split('-', 1)[0]

    add('Client OAuth Google de la marque', bool(client_id),
        f'projet {project}' if client_id else 'non configuré')
    add('Clé API (Picker)', bool(api_key),
        'présente' if api_key else f'{prefix}_GOOGLEDRIVE_API_KEY absente')

    app_id = _setting(brand, 'app_id')
    if not app_id:
        add('Numéro de projet (APP_ID)', True, 'non renseigné (facultatif)')
    else:
        same = not project or app_id == project
        add('Numéro de projet (APP_ID)', same,
            f'{app_id}, même projet que le client OAuth' if same else
            f'{app_id}, mais le client OAuth est dans le projet {project} : la '
            f'clé API doit être créée dans le projet {project} et '
            f'{prefix}_GOOGLEDRIVE_APP_ID mis à {project}')

    if not api_key:
        return checks
    try:
        resp = requests.get(f'{DRIVE_API}/files',
                            params={'pageSize': 1, 'key': api_key},
                            headers={'Referer': origin.rstrip('/') + '/'},
                            timeout=10)
    except requests.RequestException:
        add('Google accepte la clé', False, 'Google injoignable depuis le serveur')
        return checks
    try:
        err = resp.json().get('error') or {}
    except (ValueError, AttributeError):
        err = {}
    reason, key_project = None, None
    for d in err.get('details') or []:
        reason = reason or d.get('reason')
        meta = d.get('metadata') or {}
        key_project = key_project or (meta.get('consumer') or '').replace('projects/', '') or None
    # A key Google accepted, on a call that needs a user: 401, or a 403 about
    # the (missing) user's permissions, which carries no key-related reason.
    if resp.status_code in (200, 401) or (resp.status_code == 403 and not reason):
        add('Google accepte la clé', True, f'pour {origin}')
        return checks
    detail = _KEY_REASONS.get(reason, f'Google a répondu {resp.status_code}'
                                      f'{" (" + reason + ")" if reason else ""}')
    detail = detail.format(origin=origin, project=key_project or '?')
    if key_project and project and key_project != project:
        detail += (f' La clé appartient au projet {key_project}, pas au projet '
                   f'{project} du client OAuth.')
    add('Google accepte la clé', False, detail)
    return checks
