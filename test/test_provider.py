from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep

import Ice
from media_provider import Spotifice, main
from metadata import identify

from .authutil import make_users_file
from .icetest import IceTestCase
from .timeutil import wait_until

MEDIA = Path('test/media')


class TestProvider(IceTestCase):
    provider_port = 10000
    provider_identity = 'mediaProvider0'
    render_port = 10001
    render_identity = 'mediaRender0'

    def extra_provider_props(self):
        return {}

    def setUp(self):
        provider_props = {
            'Spotifice.MediaProviderAdapter.Endpoints': f'tcp -p {self.provider_port}',
            'Spotifice.MediaProvider.Content': str(MEDIA),
            'Spotifice.MediaProvider.UsersFile': str(make_users_file(self)),
            'Spotifice.MediaProvider.Identity': self.provider_identity
        }
        provider_props.update(self.extra_provider_props())
        provider_strprx = f'{self.provider_identity}:tcp -p {self.provider_port} -t 500'
        self.create_server(main, provider_props)
        self.sut = self.create_proxy(provider_strprx, Spotifice.MediaProviderPrx)

    def render_proxy(self):
        """Referencia a un render (no hace falta que exista: el provider no la invoca)."""
        proxy = self.client_ic.stringToProxy(
            f'{self.render_identity}:tcp -p {self.render_port}')
        return Spotifice.MediaRenderPrx.uncheckedCast(proxy)

    def authenticate(self, username='user', password='secret'):
        return self.sut.authenticate(self.render_proxy(), username, password)


class MusicLibraryTestsBase(TestProvider):
    def test_get_all_tracks(self):
        tracks = self.sut.get_all_tracks()
        self.assertEqual(len(tracks), 4)
        self.assertEqual(tracks[0].title, '1s')

    def test_get_track_info(self):
        track = self.sut.get_track_info(identify(MEDIA / '1s.mp3'))
        self.assertEqual(track.title, '1s')

    def test_track_id_does_not_depend_on_the_filename(self):
        track = self.sut.get_track_info(identify(MEDIA / '1s.mp3'))

        self.assertNotIn('1s', track.id)
        self.assertNotIn('.mp3', track.id)

    def test_get_track_info_wrong_track(self):
        with self.assertRaises(Spotifice.TrackError) as cm:
            self.sut.get_track_info('bad-track-id')

        self.assertEqual(cm.exception.item, 'bad-track-id')
        self.assertEqual(cm.exception.reason, 'Track not found')


class AuthManagerTestsBase(TestProvider):
    def test_authenticate(self):
        session = self.authenticate()

        self.assertIsNotNone(session)
        self.assertEqual(session.ice_id(), '::Spotifice::SecureStreamManager')

    def test_wrong_password(self):
        with self.assertRaises(Spotifice.AuthError) as cm:
            self.authenticate('user', 'wrong-password')

        self.assertEqual(cm.exception.item, 'user')
        self.assertEqual(cm.exception.reason, 'Invalid credentials')

    def test_unknown_user(self):
        with self.assertRaises(Spotifice.AuthError) as cm:
            self.authenticate('nobody', 'secret')

        self.assertEqual(cm.exception.item, 'nobody')

    def test_password_of_another_user(self):
        with self.assertRaises(Spotifice.AuthError):
            self.authenticate('jdoe', 'secret')

    def test_authenticate_null_render(self):
        with self.assertRaises(Spotifice.BadReference):
            self.sut.authenticate(None, 'user', 'secret')

    def test_get_user_info(self):
        info = self.authenticate().get_user_info()

        self.assertEqual(info.username, 'user')
        self.assertEqual(info.fullname, 'Testing User')
        self.assertEqual(info.email, 'test.user@example.com')

        created_at = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
        self.assertEqual(info.created_at, created_at)

    def test_each_authentication_creates_its_own_session(self):
        session1 = self.authenticate('user', 'secret')
        session2 = self.authenticate('jdoe', 'jdoe123')

        self.assertNotEqual(session1.ice_getIdentity(), session2.ice_getIdentity())
        self.assertEqual(session1.get_user_info().username, 'user')
        self.assertEqual(session2.get_user_info().username, 'jdoe')

    def test_closed_session_does_not_exist(self):
        session = self.authenticate()

        session.close()

        with self.assertRaises(Ice.ObjectNotExistException):
            session.get_user_info()

    def test_closing_a_session_does_not_affect_the_others(self):
        session1 = self.authenticate('user', 'secret')
        session2 = self.authenticate('jdoe', 'jdoe123')

        session1.close()

        self.assertEqual(session2.get_user_info().username, 'jdoe')


class SecureStreamManagerTestsBase(TestProvider):
    def test_open_stream_wrong_track(self):
        session = self.authenticate()

        with self.assertRaises(Spotifice.TrackError) as cm:
            session.open_stream('bad-track-id')

        self.assertEqual(cm.exception.item, 'bad-track-id')
        self.assertEqual(cm.exception.reason, 'Track not found')

    def test_get_audio_chunk(self):
        session = self.authenticate()
        track_id = self.sut.get_all_tracks()[0].id

        session.open_stream(track_id)
        chunk = session.get_chunk(1024)

        self.assertEqual(len(chunk), 1024)
        self.assertTrue(chunk.startswith(b'OggS'))

    def test_get_audio_chunk_not_started_stream(self):
        session = self.authenticate()

        with self.assertRaises(Spotifice.StreamError) as cm:
            session.get_chunk(1024)

        self.assertEqual(cm.exception.item, self.render_identity)
        self.assertEqual(cm.exception.reason, 'No open stream for render')

    def test_close_stream(self):
        session = self.authenticate()
        session.open_stream(self.sut.get_all_tracks()[0].id)

        session.close_stream()

        with self.assertRaises(Spotifice.StreamError):
            session.get_chunk(1024)

    def test_close_stream_is_idempotent(self):
        session = self.authenticate()

        session.close_stream()
        session.close_stream()

    def test_streams_are_independent_between_sessions(self):
        session1 = self.authenticate('user', 'secret')
        session2 = self.authenticate('jdoe', 'jdoe123')

        session1.open_stream(self.sut.get_all_tracks()[0].id)

        with self.assertRaises(Spotifice.StreamError):
            session2.get_chunk(1024)

    def test_open_stream_after_closing_the_session(self):
        session = self.authenticate()
        session.close()

        with self.assertRaises(Ice.ObjectNotExistException):
            session.open_stream(self.sut.get_all_tracks()[0].id)


# --- Caducidad de sesiones (ejercicio 4) ---

SESSION_TIMEOUT = 1  # segundos


class SessionLeaseTestsBase(TestProvider):
    def extra_provider_props(self):
        return {'Spotifice.MediaProvider.SessionTimeoutSecs': str(SESSION_TIMEOUT)}

    def exists(self, session):
        try:
            session.ice_ping()
            return True
        except Ice.ObjectNotExistException:
            return False

    def keep_busy(self, seconds, operation):
        """Ejecuta operation() cada cuarto de plazo durante 'seconds' segundos."""
        end = monotonic() + seconds
        while monotonic() < end:
            operation()
            sleep(SESSION_TIMEOUT / 4)

    # --- is_alive / is_valid_session ---

    def test_new_session_is_alive(self):
        session = self.authenticate()

        self.assertTrue(session.is_alive())
        self.assertTrue(self.sut.is_valid_session(session))

    def test_is_valid_session_null(self):
        with self.assertRaises(Spotifice.BadReference):
            self.sut.is_valid_session(None)

    def test_is_valid_session_closed_session(self):
        session = self.authenticate()
        session.close()

        self.assertFalse(self.sut.is_valid_session(session))

    def test_is_valid_session_unknown_session(self):
        ghost = self.client_ic.stringToProxy(f'ghost:tcp -p {self.provider_port}')
        ghost = Spotifice.SecureStreamManagerPrx.uncheckedCast(ghost)

        self.assertFalse(self.sut.is_valid_session(ghost))

    # --- Caducidad ---

    def test_inactive_session_expires(self):
        session = self.authenticate()

        self.assertTrue(wait_until(lambda: not self.sut.is_valid_session(session)))
        self.assertTrue(wait_until(lambda: not self.exists(session)))

    def test_expired_session_is_closed_like_close(self):
        session = self.authenticate()
        wait_until(lambda: not self.exists(session))

        with self.assertRaises(Ice.ObjectNotExistException):
            session.get_user_info()

    def test_renew_keeps_the_session_alive(self):
        session = self.authenticate()

        self.keep_busy(2 * SESSION_TIMEOUT, session.renew)

        self.assertTrue(session.is_alive())
        self.assertTrue(self.sut.is_valid_session(session))

    def test_streaming_keeps_the_session_alive(self):
        session = self.authenticate()
        session.open_stream(identify(MEDIA / '4s.mp3'))

        self.keep_busy(2 * SESSION_TIMEOUT, lambda: session.get_chunk(256))

        self.assertTrue(session.is_alive())

    def test_get_user_info_and_is_alive_do_not_renew(self):
        session = self.authenticate()

        def expired():
            try:
                session.get_user_info()
                session.is_alive()
                return False
            except Ice.ObjectNotExistException:
                return True

        self.assertTrue(wait_until(expired, timeout=3 * SESSION_TIMEOUT, interval=0.1))

    def test_sessions_expire_independently(self):
        idle = self.authenticate('user', 'secret')
        active = self.authenticate('jdoe', 'jdoe123')

        self.keep_busy(1.8 * SESSION_TIMEOUT, active.renew)

        self.assertFalse(self.sut.is_valid_session(idle))
        self.assertTrue(self.sut.is_valid_session(active))
