#!/usr/bin/env python3

import sys
from time import sleep

import Ice

Ice.loadSlice(f'-I{Ice.getSliceDir()} spotifice_v4.ice')
import Spotifice  # type: ignore # noqa: E402


def get_proxy(ic, property, cls):
    proxy = ic.propertyToProxy(property)

    for _ in range(5):
        try:
            proxy.ice_ping()
            break
        except Ice.ConnectionRefusedException:
            sleep(0.5)

    object = cls.checkedCast(proxy)
    if object is None:
        raise RuntimeError(f'Invalid proxy for {property}')

    return object


def main(ic):
    provider = get_proxy(ic, 'Spotifice.MediaProvider.Proxy', Spotifice.MediaProviderPrx)
    render = get_proxy(ic, 'Spotifice.MediaRender.Proxy', Spotifice.MediaRenderPrx)

    print("Fetching all tracks...")
    tracks = provider.get_all_tracks()
    for t in tracks:
        print(f"- {t.title}")

    if not tracks:
        print("No tracks found.")
        return

    stream_mng = provider.authenticate(render, 'user', 'secret')
    info = stream_mng.get_user_info()
    print(f"Authenticated as {info.fullname} <{info.email}>")
    print(f"Session valid: {provider.is_valid_session(stream_mng)}")

    render.bind_media_provider(provider, stream_mng)
    render.stop()

    print("Loading track into MediaRender...")
    render.load_track(tracks[0].id)
    render.play()
    sleep(5)  # Let it play for 5 seconds

    render.stop()
    render.unbind_media_provider()

    stream_mng.renew()
    print(f"Session alive after renew(): {stream_mng.is_alive()}")

    stream_mng.close()
    print(f"Session closed. Valid now: {provider.is_valid_session(stream_mng)}")


if __name__ == '__main__':
    if len(sys.argv) < 2:
        sys.exit("Usage: media_control.py --Ice.Config=<config-file>")

    with Ice.initialize(sys.argv) as communicator:
        main(communicator)
