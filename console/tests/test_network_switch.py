import unittest
from unittest.mock import patch

from app.system import network


class NetworkSwitchAnnouncementTests(unittest.TestCase):
    def test_switch_between_station_networks_announces_new_connection(self):
        with patch.object(network, "_current_network", return_value=("station", "old")), \
                patch.object(network, "_send", return_value={"sent": True}), \
                patch.object(network, "_announce_switch") as announce:
            network.connect({"ssid": "new", "password": "secret"})
        announce.assert_called_once_with("station", "new")

    def test_reselecting_the_same_station_does_not_queue_a_switch(self):
        with patch.object(network, "_current_network", return_value=("station", "same")), \
                patch.object(network, "_send", return_value={"sent": True}), \
                patch.object(network, "_announce_switch") as announce:
            network.connect({"ssid": "same", "password": "secret"})
        announce.assert_not_called()
