"""
Unit tests for RouteApp / RouteService in jarvis_cd.core.route_pkg.
"""
import unittest
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..'))


def _make_route_app_instance():
    """
    Create a minimal concrete subclass of RouteApp and return an instance.
    Patches Jarvis.get_instance() so no real config is needed.
    """
    from jarvis_cd.core.route_pkg import RouteApp

    class ConcreteApp(RouteApp):
        """Minimal concrete subclass — inherits all RouteApp lifecycle methods."""
        pass

    mock_jarvis = MagicMock()
    mock_pipeline = MagicMock()

    with patch('jarvis_cd.core.config.Jarvis.get_instance', return_value=mock_jarvis):
        with patch.object(ConcreteApp, '_detect_pkg_dir', return_value=None):
            app = ConcreteApp.__new__(ConcreteApp)
            app.jarvis = mock_jarvis
            app.pipeline = mock_pipeline
            app.pkg_dir = None
            app.config_dir = None
            app.shared_dir = None
            app.private_dir = None
            app.env = {}
            app.mod_env = {}
            app.config = {'interceptors': {}}
            app.pkg_type = None
            app.global_id = None
            app.pkg_id = None

    return app


class TestRouteAppConfigureMenu(unittest.TestCase):

    def setUp(self):
        self.app = _make_route_app_instance()

    def test_configure_menu_has_deploy_mode(self):
        """_configure_menu() returns a list containing an item with name='deploy_mode'."""
        menu = self.app._configure_menu()
        names = [item['name'] for item in menu]
        self.assertIn('deploy_mode', names)

    def test_configure_menu_default_is_default(self):
        """The default value for deploy_mode is 'default'."""
        menu = self.app._configure_menu()
        deploy_item = next(item for item in menu if item['name'] == 'deploy_mode')
        self.assertEqual(deploy_item['default'], 'default')


class TestRouteAppDelegation(unittest.TestCase):

    def test_start_delegates_to_subclass(self):
        """start() calls _get_delegate(deploy_mode).start()."""
        app = _make_route_app_instance()
        app.config['deploy_mode'] = 'custom'

        mock_delegate = MagicMock()
        with patch.object(app, '_get_delegate', return_value=mock_delegate) as mock_get:
            app.start()

        mock_get.assert_called_once_with('custom')
        mock_delegate.start.assert_called_once()


class TestRouteService(unittest.TestCase):

    def test_route_service_is_importable(self):
        """RouteService is importable from jarvis_cd.core.route_pkg."""
        from jarvis_cd.core.route_pkg import RouteService
        self.assertTrue(issubclass(RouteService, object))

    def test_route_service_is_alias_for_route_app(self):
        """RouteService inherits from RouteApp."""
        from jarvis_cd.core.route_pkg import RouteApp, RouteService
        self.assertTrue(issubclass(RouteService, RouteApp))


class TestDeclaredStop(unittest.TestCase):
    """jarvis execution stop falls back to cancel when no package declares a stop."""

    def test_base_no_op_stop_does_not_count(self):
        from jarvis_cd.core.pipeline import _class_declares_stop
        from jarvis_cd.core.pkg import Application, Library

        class Plain(Application):
            pass

        class Lib(Library):
            pass

        self.assertFalse(_class_declares_stop(Plain))
        self.assertFalse(_class_declares_stop(Lib))

    def test_own_stop_counts(self):
        from jarvis_cd.core.pipeline import _class_declares_stop
        from jarvis_cd.core.pkg import Application

        class Stoppable(Application):
            def stop(self):
                self._stopped = True

        class Child(Stoppable):
            pass

        self.assertTrue(_class_declares_stop(Stoppable))
        self.assertTrue(_class_declares_stop(Child))

    def test_empty_stop_does_not_count(self):
        from jarvis_cd.core.pipeline import _class_declares_stop, _classify_class_stop
        from jarvis_cd.core.pkg import Application

        class DocOnly(Application):
            def stop(self):
                """No graceful stop."""

        class PassOnly(Application):
            def stop(self):
                pass

        class EllipsisOnly(Application):
            def stop(self):
                ...

        class DocAndPass(Application):
            def stop(self):
                """No graceful stop."""
                pass

        class ReturnNone(Application):
            def stop(self):
                return None

        for cls in (DocOnly, PassOnly, EllipsisOnly, DocAndPass, ReturnNone):
            self.assertFalse(_class_declares_stop(cls))
            self.assertEqual(_classify_class_stop(cls), 'empty')

    def test_unreadable_stop_source_counts_as_declared(self):
        from jarvis_cd.core.pipeline import _class_declares_stop
        from jarvis_cd.core.pkg import Application

        ns = {'Application': Application}
        exec('class Dynamic(Application):\n    def stop(self):\n        pass\n', ns)
        self.assertTrue(_class_declares_stop(ns['Dynamic']))

    def test_route_app_asks_its_delegate(self):
        from types import SimpleNamespace

        from jarvis_cd.core.pipeline import _class_declares_stop, _classify_class_stop
        from jarvis_cd.core.pkg import Application
        from jarvis_cd.core.route_pkg import RouteApp

        class Routed(RouteApp):
            pass

        class RoutedDefault(Application):
            pass

        class RoutedEmpty(Application):
            def stop(self):
                """Delegate has no graceful stop."""

        class RoutedContainer(Application):
            def stop(self):
                self._stopped = True

        delegates = SimpleNamespace(
            RoutedDefault=RoutedDefault,
            RoutedEmpty=RoutedEmpty,
            RoutedContainer=RoutedContainer,
        )
        with patch('importlib.import_module', return_value=delegates):
            self.assertFalse(_class_declares_stop(Routed, 'default'))
            self.assertFalse(_class_declares_stop(Routed, 'empty'))
            self.assertEqual(_classify_class_stop(Routed, 'empty'), 'empty')
            self.assertTrue(_class_declares_stop(Routed, 'container'))
        with patch('importlib.import_module', side_effect=ImportError('none')):
            self.assertTrue(_class_declares_stop(Routed, 'default'))


if __name__ == '__main__':
    unittest.main()
