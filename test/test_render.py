from pathlib import Path
from time import sleep

from media_provider import main as provider_main
from media_render import Spotifice
from media_render import main as render_main
from metadata import identify

from gst_player import GstPlayer

from .authutil import make_users_file
from .icetest import IceTestCase
from .timeutil import wait_until

MEDIA = Path('test/media')


class TestRender(IceTestCase):
    provider_port = 10000
    provider_identity = 'mediaProvider0'
    render_port = 10001
    render_identity = 'mediaRender0'

    def extra_provider_props(self):
        return {}

    def extra_render_props(self):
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
        self.create_server(provider_main, provider_props)

        player = GstPlayer()
        player.start()
        self.addCleanup(player.shutdown)

        render_props = {
            'Spotifice.MediaRenderAdapter.Endpoints': f'tcp -p {self.render_port}',
            'Spotifice.MediaRender.Identity': self.render_identity
        }
        render_props.update(self.extra_render_props())
        render_strprx = f'{self.render_identity}:tcp -p {self.render_port} -t 500'
        self.create_server(render_main, render_props, player)

        self.provider = self.create_proxy(provider_strprx, Spotifice.MediaProviderPrx)
        self.music_lib = self.provider
        self.sut = self.create_proxy(render_strprx, Spotifice.MediaRenderPrx)

    def authenticate(self, username='user', password='secret'):
        return self.provider.authenticate(self.sut, username, password)

    def bind(self):
        self.session = self.authenticate()
        self.sut.bind_media_provider(self.provider, self.session)


class PlaybackTestsBase(TestRender):
    def test_id(self):
        self.assertEqual(self.sut.ice_id(), '::Spotifice::MediaRender')

    def test_stop_is_idempotent(self):
        self.sut.stop()
        self.sut.stop()

    def test_play_unbound_provider(self):
        with self.assertRaises(Spotifice.BadReference) as cm:
            self.sut.play()

        self.assertEqual(cm.exception.reason, "No MediaProvider bound")

    def test_play_unloaded_track(self):
        self.bind()

        with self.assertRaises(Spotifice.TrackError) as cm:
            self.sut.play()

        self.assertEqual(cm.exception.reason, "No track loaded")

    def test_normal_play(self):
        self.bind()
        self.sut.load_track(identify(MEDIA / '2s.mp3'))

        self.sut.play()

    def test_can_not_play_if_player_busy(self):
        self.bind()
        self.sut.load_track(identify(MEDIA / '2s.mp3'))

        self.sut.play()

        with self.assertRaises(Spotifice.PlayerError) as cm:
            self.sut.play()

        self.assertEqual(cm.exception.reason, "Already playing")

    def test_load_track_while_playing(self):
        self.bind()
        self.sut.load_track(identify(MEDIA / '4s.mp3'))
        self.sut.play()

        self.sut.load_track(identify(MEDIA / '2s.mp3'))

        self.assertEqual(self.sut.get_current_track().id, identify(MEDIA / '2s.mp3'))


# --- Autenticación y sesiones (ejercicio 3) ---

class SessionTestsBase(TestRender):
    def test_bind_without_stream_manager(self):
        with self.assertRaises(Spotifice.BadReference):
            self.sut.bind_media_provider(self.provider, None)

    def test_bind_without_provider(self):
        session = self.authenticate()

        with self.assertRaises(Spotifice.BadReference):
            self.sut.bind_media_provider(None, session)

    def test_bind_with_a_closed_session(self):
        session = self.authenticate()
        session.close()

        with self.assertRaises(Spotifice.BadReference):
            self.sut.bind_media_provider(self.provider, session)

    def test_failed_bind_does_not_bind(self):
        with self.assertRaises(Spotifice.BadReference):
            self.sut.bind_media_provider(self.provider, None)

        with self.assertRaises(Spotifice.BadReference) as cm:
            self.sut.play()

        self.assertEqual(cm.exception.reason, "No MediaProvider bound")

    def test_play_after_closing_the_session(self):
        self.bind()
        self.sut.load_track(identify(MEDIA / '2s.mp3'))

        self.session.close()

        with self.assertRaises(Spotifice.BadReference):
            self.sut.play()

    def test_stop_after_closing_the_session(self):
        self.bind()
        self.sut.load_track(identify(MEDIA / '4s.mp3'))
        self.sut.play()

        self.session.close()

        self.sut.stop()

    def test_unbind_after_closing_the_session(self):
        self.bind()
        self.session.close()

        self.sut.unbind_media_provider()

        with self.assertRaises(Spotifice.BadReference) as cm:
            self.sut.play()

        self.assertEqual(cm.exception.reason, "No MediaProvider bound")

    def test_play_after_unbind(self):
        self.bind()
        self.sut.load_track(identify(MEDIA / '2s.mp3'))
        self.sut.unbind_media_provider()

        with self.assertRaises(Spotifice.BadReference):
            self.sut.play()


# --- Renovación de la sesión (ejercicio 4) ---

SESSION_TIMEOUT = 1  # segundos (en el provider)
SESSION_RENEW = 0.3  # segundos (en el render)


class SessionLeaseTestsBase(TestRender):
    def extra_provider_props(self):
        return {'Spotifice.MediaProvider.SessionTimeoutSecs': str(SESSION_TIMEOUT)}

    def extra_render_props(self):
        return {'Spotifice.MediaRender.SessionRenewSecs': str(SESSION_RENEW)}

    def test_bound_render_keeps_its_session_alive(self):
        self.bind()

        sleep(2 * SESSION_TIMEOUT)  # el doble del plazo, sin tocar nada

        self.assertTrue(self.provider.is_valid_session(self.session))

    def test_unbound_render_lets_the_session_expire(self):
        self.bind()
        self.sut.unbind_media_provider()

        self.assertTrue(wait_until(
            lambda: not self.provider.is_valid_session(self.session)))

    def test_render_unbinds_when_its_session_disappears(self):
        self.bind()
        self.session.close()

        def unbound():
            try:
                self.sut.play()
            except Spotifice.BadReference as e:
                return e.reason == "No MediaProvider bound"
            except Spotifice.TrackError:
                return False  # todavía vinculado: aún no ha detectado que la sesión no existe

            return False

        self.assertTrue(wait_until(unbound))
