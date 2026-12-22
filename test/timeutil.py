from time import monotonic, sleep


def wait_until(condition, timeout=3.0, interval=0.05):
    """Espera lo justo: devuelve True en cuanto se cumple la condición, o False al agotar el plazo."""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if condition():
            return True
        sleep(interval)

    return condition()
