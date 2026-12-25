"""Notification interface so the control loop can run without a real backend."""

from abc import ABC, abstractmethod


class Notifier(ABC):
    @abstractmethod
    def send(self, name, *, temperature_trip=None): ...
    @abstractmethod
    def check(self, settings, control, **kwargs): ...
    @abstractmethod
    def get_targets(self, notify_data): ...


class LiveNotifier(Notifier):
    def send(self, name, *, temperature_trip=None):
        from notify.notifications import send_notifications

        send_notifications(name, temperature_trip=temperature_trip)

    def check(self, settings, control, **kwargs):
        from notify.notifications import check_notify

        return check_notify(settings, control, **kwargs)

    def get_targets(self, notify_data):
        from common.common import get_notify_targets

        return get_notify_targets(notify_data)
