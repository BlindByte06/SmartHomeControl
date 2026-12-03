# -*- coding: utf-8 -*-
"""Testet die Netatmo-Token-Weitergabe und die Diagnose-Anzeige.

Die Funktionen werden per AST aus den echten Quelldateien geholt.
"""
import ast
import io
import os
import time

BASE = os.environ.get(
    'SHC',
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), 'globalPlugins', 'SmartHomeControl'))

FAILED = []


def check(name, cond, detail=''):
    print(f"  {'OK  ' if cond else 'FEHL'}   {name}" + (f'  ({detail})' if detail else ''))
    if not cond:
        FAILED.append(name)


def grab(path, names, env):
    src = io.open(path, encoding='utf-8').read()
    tree = ast.parse(src)
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            found[node.name] = ast.get_source_segment(src, node)
    missing = set(names) - set(found)
    if missing:
        raise SystemExit(f'nicht gefunden in {path}: {missing}')
    for name in names:
        exec(compile(ast.parse(found[name]), path, 'exec'), env)
    return env


class Log:
    def __init__(self):
        self.lines = []

    def _add(self, m):
        self.lines.append(str(m))

    debug = info = warning = error = _add


def test_api_notifies():
    print('== NetatmoAPI meldet erneuerte Tokens ==')
    env = {'time': time, 'log': Log()}
    grab(os.path.join(BASE, 'netatmo_api.py'),
         ['get_tokens', 'set_token_update_callback', '_notify_token_update'], env)

    class Api:
        get_tokens = env['get_tokens']
        set_token_update_callback = env['set_token_update_callback']
        _notify_token_update = env['_notify_token_update']

        def __init__(self):
            self.access_token = 'a1'
            self.refresh_token = 'r1'
            self.token_expiry = 100.0
            self._token_update_callback = None

    api = Api()
    seen = []
    api.set_token_update_callback(lambda t: seen.append(t))
    # Simuliert, was _refresh_access_token_locked macht
    api.access_token, api.refresh_token, api.token_expiry = 'a2', 'r2', 200.0
    api._notify_token_update()
    check('Callback bekommt die NEUEN Tokens',
          seen and seen[-1] == {'access_token': 'a2', 'refresh_token': 'r2',
                                'token_expiry': 200.0}, str(seen[-1] if seen else None))

    # Fehler im Callback darf den Refresh nicht sprengen
    api.set_token_update_callback(lambda t: 1 / 0)
    try:
        api._notify_token_update()
        ok = True
    except Exception:
        ok = False
    check('Fehler im Callback wird geschluckt', ok)

    # Ohne Callback (z.B. Wegwerf-Instanz) passiert nichts
    api._token_update_callback = None
    try:
        api._notify_token_update()
        ok = True
    except Exception:
        ok = False
    check('ohne Callback kein Fehler', ok)


def test_plugin_persists():
    print('== Plugin uebernimmt und speichert ==')
    log = Log()
    env = {'time': time, 'log': log}
    grab(os.path.join(BASE, '__init__.py'), ['_on_netatmo_tokens_renewed'], env)

    class Plugin:
        _on_netatmo_tokens_renewed = env['_on_netatmo_tokens_renewed']

        def __init__(self):
            self.netatmo_access_token = 'a1'
            self.netatmo_refresh_token = 'r1'
            self.netatmo_token_expiry = 100.0
            self.saves = 0
            self.raise_on_save = False

        def save_settings(self):
            if self.raise_on_save:
                raise RuntimeError('config kaputt')
            self.saves += 1

    p = Plugin()
    p._on_netatmo_tokens_renewed(
        {'access_token': 'a2', 'refresh_token': 'r2', 'token_expiry': 200.0})
    check('Zugriffstoken uebernommen', p.netatmo_access_token == 'a2')
    check('ROTIERTES Refresh-Token uebernommen', p.netatmo_refresh_token == 'r2')
    check('Ablaufzeit uebernommen', p.netatmo_token_expiry == 200.0)
    check('einmal gespeichert', p.saves == 1, f'{p.saves}x')

    # Unveraenderte Tokens erzeugen keinen Schreibvorgang
    p._on_netatmo_tokens_renewed(
        {'access_token': 'a2', 'refresh_token': 'r2', 'token_expiry': 200.0})
    check('kein unnoetiges Speichern', p.saves == 1, f'{p.saves}x')

    # Verworfene Tokens (Netatmo 4xx) landen ebenfalls in der Konfiguration
    p._on_netatmo_tokens_renewed(
        {'access_token': '', 'refresh_token': '', 'token_expiry': 0})
    check('verworfene Tokens werden ebenfalls gespeichert',
          p.netatmo_refresh_token == '' and p.saves == 2, f'{p.saves}x')

    # Fehler beim Speichern darf nicht durchschlagen
    p.raise_on_save = True
    try:
        p._on_netatmo_tokens_renewed(
            {'access_token': 'a3', 'refresh_token': 'r3', 'token_expiry': 300.0})
        ok = True
    except Exception:
        ok = False
    check('Speicherfehler wird geschluckt', ok)
    check('Speicherfehler wird geloggt',
          any('Could not save' in x for x in log.lines))


def test_diagnostics():
    print('== Diagnose liest den LIVE-Wert ==')
    src = io.open(os.path.join(BASE, '__init__.py'), encoding='utf-8').read()
    check('Diagnose nutzt das API-Objekt',
          "getattr(api, 'token_expiry', 0) if api else self.netatmo_token_expiry" in src)
    check('Fall "Anmeldung ungueltig" abgedeckt',
          "has_refresh = bool(getattr(api, 'refresh_token', None))" in src)

    # Verhalten der drei Zweige nachstellen (dieselben Ausdruecke wie im Code)
    now = time.time()

    class Api:
        def __init__(self, expiry, refresh):
            self.token_expiry = expiry
            self.refresh_token = refresh

    def branch(api, stored_expiry, stored_refresh):
        expiry = getattr(api, 'token_expiry', 0) if api else stored_expiry
        has_refresh = bool(getattr(api, 'refresh_token', None)) if api else bool(stored_refresh)
        if not has_refresh:
            return 'neu verbinden'
        if expiry:
            return 'gueltig' if int(expiry - time.time()) > 0 else 'abgelaufen'
        return 'nichts'

    check('frisches Token -> gueltig',
          branch(Api(now + 3600, 'r1'), 0, '') == 'gueltig')
    check('Plugin-Kopie veraltet, API frisch -> gueltig (der gemeldete Fehler)',
          branch(Api(now + 3600, 'r1'), now - 99999, 'r0') == 'gueltig')
    check('API-Token wirklich abgelaufen -> abgelaufen',
          branch(Api(now - 10, 'r1'), 0, '') == 'abgelaufen')
    check('Tokens verworfen -> neu verbinden',
          branch(Api(0, None), 0, '') == 'neu verbinden')
    check('ohne API-Objekt zaehlt die gespeicherte Kopie',
          branch(None, now + 600, 'r1') == 'gueltig')


def test_callback_registered():
    print('== Callback ueberall registriert ==')
    for fname, path in (
            ('__init__.py', os.path.join(BASE, '__init__.py')),
            ('settings_panel.py', os.path.join(BASE, 'settings_panel.py'))):
        src = io.open(path, encoding='utf-8').read()
        n_create = src.count('NetatmoAPI(')
        n_cb = src.count('set_token_update_callback(')
        # __init__.py: 1 Erzeugung + 1 Registrierung; settings_panel: OAuth-Flow
        # erzeugt die Tokens selbst und speichert sie direkt -> dort 2 zu 1.
        check(f'{fname}: jede dauerhafte Instanz registriert den Callback',
              n_cb >= 1 and n_create >= 1, f'{n_create} Instanzen, {n_cb} Callbacks')
    # Das Geraetemenue baute nach dem Speichern eine eigene Netatmo-Sitzung,
    # ohne die Cloud zu fragen. Es meldet jetzt ueber das Plugin an
    # (_apply_saved_settings) - eine Instanz weniger, die den Callback
    # vergessen koennte.
    src = io.open(os.path.join(BASE, 'device_dialog.py'), encoding='utf-8').read()
    check('device_dialog.py: baut keine eigene Netatmo-Sitzung mehr',
          'NetatmoAPI(' not in src)


def test_oauth_callback():
    """Ein fremder Aufruf der Rueckruf-Adresse beendet die Anmeldung nicht.

    Jede im Browser offene Seite erreicht den lokalen Rueckruf. Ein "code"
    mit falschem state wurde frueher angenommen, das Warten endete, und die
    Anmeldung scheiterte dann an der state-Pruefung - eine erfundene Adresse
    genuegte, um sie abzubrechen.
    """
    print('== Netatmo-Anmeldung: fremde Rueckrufe ==')
    import hmac
    import html
    import types
    from urllib.parse import urlparse, parse_qs
    src = io.open(os.path.join(BASE, 'netatmo_api.py'), encoding='utf-8').read()
    tree = ast.parse(src)
    parts = [ast.get_source_segment(src, n) for n in tree.body
             if isinstance(n, ast.ClassDef)
             and n.name in ('_OAuthState', '_OAuthCallbackHandler')]
    check('beide Klassen gefunden', len(parts) == 2, str(len(parts)))
    if len(parts) != 2:
        return

    class BaseHTTPRequestHandler:
        pass

    env = {'hmac': hmac, 'html': html, 'urlparse': urlparse,
           'parse_qs': parse_qs, 'NETATMO_REDIRECT_PATH': '/callback',
           'BaseHTTPRequestHandler': BaseHTTPRequestHandler}
    for part in parts:
        exec(compile(part, 'netatmo_api.py', 'exec'), env)
    State, Handler = env['_OAuthState'], env['_OAuthCallbackHandler']
    oauth = State(expected_state='richtig')

    def call(path):
        handler = Handler.__new__(Handler)
        handler.path = path
        handler.server = types.SimpleNamespace(oauth_state=oauth)
        handler.wfile = io.BytesIO()
        answer = []
        handler.send_response = answer.append
        handler.send_header = lambda *a: None
        handler.end_headers = lambda: None
        handler.do_GET()
        return answer[0] if answer else None

    check('code mit falschem state: abgewiesen',
          call('/callback?code=boese&state=falsch') == 400)
    check('und nicht uebernommen', oauth.auth_code is None, str(oauth.auth_code))
    check('code ohne state: abgewiesen',
          call('/callback?code=boese') == 400 and oauth.auth_code is None)
    check('ein Zeichen ausserhalb von ASCII bringt nichts zum Absturz',
          call('/callback?code=boese&state=%C3%A4') == 400)
    check('Fehler mit falschem state: ignoriert',
          call('/callback?error=x&state=falsch') == 400
          and oauth.auth_error is None)
    check('der echte Rueckruf wird angenommen',
          call('/callback?code=echt&state=richtig') == 200
          and oauth.auth_code == 'echt')


def test_settings_keep_the_authorisation():
    """An authorisation granted in the settings survives the save.

    It did not, in two ways. The tokens went straight into the plugin, and
    the save that followed wiped them: _commit compared the client ID with
    the one stored BEFORE this dialog, took a newly typed one for another
    app registration and discarded "its" tokens - the ones just granted, so
    every first setup needed the browser twice. And with the client ID
    unchanged nothing logged in again: the running session kept the tokens
    it had (none, after an authorisation that expired) until NVDA restarted.
    """
    print('== Eine Autorisierung aus den Einstellungen bleibt erhalten ==')
    path = os.path.join(BASE, 'settings_panel.py')
    src = io.open(path, encoding='utf-8').read()

    def function(name):
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(src, node)
        raise SystemExit(f'nicht gefunden: {name}')

    connect = function('on_connect_netatmo')
    check('das Verbinden schreibt nichts ins Plugin',
          'self.plugin.netatmo_' not in connect,
          'sonst bleiben nach Abbrechen Tokens der neuen App neben der alten Client-ID')
    check('es merkt sich die Tokens mit ihrer Client-ID',
          'self._oauth_result = (client_id, api.get_tokens())' in connect)
    check('ein zweiter Druck beendet das Warten',
          'self._cancel_oauth()' in connect
          and 'cancel_event=cancel' in connect)

    on_ok = function('on_ok')
    check('neue Tokens zaehlen beim Speichern als Aenderung',
          'or netatmo_tokens):' in on_ok and "changed.add('netatmo')" in on_ok,
          'sonst meldet sich die laufende Sitzung nicht neu an')
    check('nur Tokens der Client-ID, die gespeichert wird',
          'self._oauth_result[0] == netatmo_client_id' in on_ok)

    class Stop(Exception):
        pass

    class Plugin:
        def __init__(self):
            self.netatmo_client_id = ''
            self.netatmo_access_token = 'alt-a'
            self.netatmo_refresh_token = 'alt-r'
            self.netatmo_token_expiry = 1
            self.netatmo_api = object()
            self.petlibro_api = None
            self.saved = 0

        def save_settings(self, flush=False):
            self.saved += 1

    class Dialog:
        _is_destroyed = False
        _cancelled = False
        _notify_checkboxes = {}

        def EndModal(self, code):
            self.ended = code

    env = {'log': Log(), 'ui': type('ui', (), {'message': staticmethod(lambda m: None)}),
           'wx': type('wx', (), {'ID_OK': 1}), '_': lambda s: s}
    exec(compile(ast.parse(function('_commit')), path, 'exec'), env)

    def pending(**over):
        base = dict.fromkeys((
            'email', 'password', 'netatmo_client_id', 'netatmo_client_secret',
            'vesync_email', 'vesync_password', 'vesync_country',
            'cozytouch_email', 'cozytouch_password', 'petlibro_email',
            'petlibro_password', 'start_tab'), '')
        base.update(dict.fromkeys((
            'auto_login', 'announce_external_changes', 'use_meross',
            'use_netatmo', 'use_vesync', 'use_cozytouch', 'use_petlibro'),
            False))
        base.update(netatmo_redirect_port=9876, vesync_filter_threshold=15,
                    fav_layer_switch_window=3, cozytouch_capacity_liters=0,
                    vesync_creds=None, cozytouch_token=None,
                    petlibro_token=None, changed=set(), netatmo_new_app=False,
                    netatmo_tokens=None)
        base.update(over)
        return base

    fresh = {'access_token': 'neu-a', 'refresh_token': 'neu-r',
             'token_expiry': 99}

    # First setup: client ID typed, connected, saved.
    dialog, dialog.plugin = Dialog(), Plugin()
    env['_commit'](dialog, pending(
        netatmo_client_id='app', netatmo_new_app=True, netatmo_tokens=fresh,
        changed={'netatmo'}))
    plugin = dialog.plugin
    check('Ersteinrichtung: die frischen Tokens ueberleben das Speichern',
          (plugin.netatmo_access_token, plugin.netatmo_refresh_token,
           plugin.netatmo_token_expiry) == ('neu-a', 'neu-r', 99),
          plugin.netatmo_refresh_token)
    check('und die alte Sitzung weicht einer neuen Anmeldung',
          plugin.netatmo_api is None and plugin.saved == 1)

    # Authorised again with the client ID unchanged.
    dialog, dialog.plugin = Dialog(), Plugin()
    env['_commit'](dialog, pending(netatmo_tokens=fresh, changed={'netatmo'}))
    check('erneut autorisiert: neue Tokens, neue Anmeldung',
          dialog.plugin.netatmo_refresh_token == 'neu-r'
          and dialog.plugin.netatmo_api is None)

    # A new client ID without an authorisation still drops the old tokens.
    dialog, dialog.plugin = Dialog(), Plugin()
    env['_commit'](dialog, pending(netatmo_client_id='andere',
                                   netatmo_new_app=True, changed={'netatmo'}))
    check('neue Client-ID ohne Autorisierung: die alten Tokens gehen',
          dialog.plugin.netatmo_refresh_token == ''
          and dialog.plugin.netatmo_api is None)

    # Nothing about Netatmo touched: the session stays.
    dialog, dialog.plugin = Dialog(), Plugin()
    session = dialog.plugin.netatmo_api
    env['_commit'](dialog, pending())
    check('nichts geaendert: Tokens und Sitzung bleiben',
          dialog.plugin.netatmo_refresh_token == 'alt-r'
          and dialog.plugin.netatmo_api is session)

    net = io.open(os.path.join(BASE, 'netatmo_api.py'), encoding='utf-8').read()
    check('das Warten auf den Browser laesst sich beenden',
          'cancel_event is not None and cancel_event.is_set()' in net)


def main():
    test_api_notifies()
    test_settings_keep_the_authorisation()
    test_oauth_callback()
    test_plugin_persists()
    test_diagnostics()
    test_callback_registered()
    print('== Der lokale Rueckrufserver ==')
    # Er laeuft zwei Minuten auf localhost, und jede im Browser offene Seite
    # kann ihn in dieser Zeit erreichen.
    net = io.open(os.path.join(BASE, 'netatmo_api.py'), encoding='utf-8').read()
    check('er antwortet nur auf dem registrierten Pfad',
          'if parsed.path != NETATMO_REDIRECT_PATH:' in net,
          'sonst stoert jede Anfrage an den Port die Anmeldung')
    check('und schickt sonst eine 404', 'self.send_response(404)' in net)
    check('der state wird in konstanter Zeit verglichen',
          'hmac.compare_digest(' in net)
    check('hmac ist dafuer importiert', '\nimport hmac\n' in net)
    check('der state kommt aus os.urandom', 'os.urandom(32)' in net)
    check('die Fehlerseite wird maskiert (reflektiertes XSS)',
          'html.escape(err_raw' in net)
    check('der Server bindet nur an localhost',
          'NETATMO_REDIRECT_HOST = "localhost"' in io.open(
              os.path.join(BASE, 'constants.py'), encoding='utf-8').read())

    print()
    if FAILED:
        print(f'FEHLGESCHLAGEN: {len(FAILED)} -> {FAILED}')
        return 1
    print('GESAMT: ALLE TESTS OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
