# -*- coding: utf-8 -*-
import unittest
from . import tools

from bottle import HTTPResponse, HTTPError, json_dumps, Route


class MyPlugin(object):
    def __init__(self):
        self.app = None
        self.add_args = {}
        self.add_content = ''

    def setup(self, app):
        self.app = app

    def apply(self, func, config):
        def wrapper(*a, **ka):
            ka.update(self.add_args)
            self.lastcall = func, a, ka
            return ''.join(func(*a, **ka)) + self.add_content
        return wrapper


class RecordPlugin(object):
    """Two instances may share the same name, like two access-log layers
    that record different stages of the same business request."""

    def __init__(self, name, log, label, fail=False):
        self.name = name
        self.log = log
        self.label = label
        self.fail = fail

    def apply(self, callback, route):
        log, label, fail = self.log, self.label, self.fail

        def wrapper(*a, **ka):
            log.append(('enter', label))
            try:
                result = callback(*a, **ka)
                if fail:
                    raise RuntimeError('boom at %s' % label)
                log.append(('done', label))
                return result
            except Exception:
                log.append(('error', label))
                raise
        return wrapper


def my_decorator(func):
    def wrapper(*a, **ka):
        return list(func(*a, **ka))[-1]



class TestPluginManagement(tools.ServerTestBase):

    def verify_installed(self, plugin, otype, **config):
        self.assertEqual(type(plugin), otype)
        self.assertEqual(plugin.config, config)
        self.assertEqual(plugin.app, self.app)
        self.assertTrue(plugin in self.app.plugins)

    def test_install_plugin(self):
        plugin = MyPlugin()
        installed = self.app.install(plugin)
        self.assertEqual(plugin, installed)
        self.assertTrue(plugin in self.app.plugins)

    def test_install_decorator(self):
        installed = self.app.install(my_decorator)
        self.assertEqual(my_decorator, installed)
        self.assertTrue(my_decorator in self.app.plugins)

    def test_install_non_plugin(self):
        self.assertRaises(TypeError, self.app.install, 'I am not a plugin')

    def test_uninstall_by_instance(self):
        plugin  = self.app.install(MyPlugin())
        plugin2 = self.app.install(MyPlugin())
        self.app.uninstall(plugin)
        self.assertTrue(plugin not in self.app.plugins)
        self.assertTrue(plugin2 in self.app.plugins)

    def test_uninstall_by_type(self):
        plugin = self.app.install(MyPlugin())
        plugin2 = self.app.install(MyPlugin())
        self.app.uninstall(MyPlugin)
        self.assertTrue(plugin not in self.app.plugins)
        self.assertTrue(plugin2 not in self.app.plugins)

    def test_uninstall_by_name(self):
        plugin = self.app.install(MyPlugin())
        plugin2 = self.app.install(MyPlugin())
        plugin.name = 'myplugin'
        self.app.uninstall('myplugin')
        self.assertTrue(plugin not in self.app.plugins)
        self.assertTrue(plugin2 in self.app.plugins)

    def test_uninstall_all(self):
        plugin = self.app.install(MyPlugin())
        plugin2 = self.app.install(MyPlugin())
        self.app.uninstall(True)
        self.assertFalse(self.app.plugins)

    def test_route_plugin(self):
        plugin = MyPlugin()
        plugin.add_content = ';foo'
        @self.app.route('/a')
        @self.app.route('/b', apply=[plugin])
        def a(): return 'plugin'
        self.assertBody('plugin', '/a')
        self.assertBody('plugin;foo', '/b')

    def test_plugin_oder(self):
        self.app.install(MyPlugin()).add_content = ';global-1'
        self.app.install(MyPlugin()).add_content = ';global-2'
        l1 = MyPlugin()
        l1.add_content = ';local-1'
        l2 = MyPlugin()
        l2.add_content = ';local-2'
        @self.app.route('/a')
        @self.app.route('/b', apply=[l1, l2])
        def a(): return 'plugin'
        self.assertBody('plugin;global-2;global-1', '/a')
        self.assertBody('plugin;local-2;local-1;global-2;global-1', '/b')

    def test_skip_by_instance(self):
        g1 = self.app.install(MyPlugin())
        g1.add_content = ';global-1'
        g2 = self.app.install(MyPlugin())
        g2.add_content = ';global-2'
        l1 = MyPlugin()
        l1.add_content = ';local-1'
        l2 = MyPlugin()
        l2.add_content = ';local-2'
        @self.app.route('/a', skip=[g2, l2])
        @self.app.route('/b', apply=[l1, l2], skip=[g2, l2])
        def a(): return 'plugin'
        self.assertBody('plugin;global-1', '/a')
        self.assertBody('plugin;local-1;global-1', '/b')

    def test_skip_by_class(self):
        g1 = self.app.install(MyPlugin())
        g1.add_content = ';global-1'
        @self.app.route('/a')
        @self.app.route('/b', skip=[MyPlugin])
        def a(): return 'plugin'
        self.assertBody('plugin;global-1', '/a')
        self.assertBody('plugin', '/b')

    def test_skip_by_name(self):
        g1 = self.app.install(MyPlugin())
        g1.add_content = ';global-1'
        g1.name = 'test'
        @self.app.route('/a')
        @self.app.route('/b', skip=['test'])
        def a(): return 'plugin'
        self.assertBody('plugin;global-1', '/a')
        self.assertBody('plugin', '/b')

    def test_skip_all(self):
        g1 = self.app.install(MyPlugin())
        g1.add_content = ';global-1'
        @self.app.route('/a')
        @self.app.route('/b', skip=[True])
        def a(): return 'plugin'
        self.assertBody('plugin;global-1', '/a')
        self.assertBody('plugin', '/b')

    def test_skip_nonlist(self):
        g1 = self.app.install(MyPlugin())
        g1.add_content = ';global-1'
        @self.app.route('/a')
        @self.app.route('/b', skip=g1)
        def a(): return 'plugin'
        self.assertBody('plugin;global-1', '/a')
        self.assertBody('plugin', '/b')

    def test_same_named_route_plugins_both_applied(self):
        # Two distinct plugin instances with the same name must both be
        # applied; name-based de-duplication must not collapse them.
        log = []
        p1 = RecordPlugin('access', log, 'accepted')
        p2 = RecordPlugin('access', log, 'artifact')
        @self.app.route('/receipt', apply=[p1, p2])
        def receipt(): return 'ok'
        self.assertBody('ok', '/receipt')
        self.assertEqual([('enter', 'accepted'), ('enter', 'artifact'),
                          ('done', 'artifact'), ('done', 'accepted')], log)

    def test_same_named_route_plugins_survive_route_reset(self):
        # A hot reload of the route must re-apply both plugin layers.
        log = []
        p1 = RecordPlugin('access', log, 'accepted')
        p2 = RecordPlugin('access', log, 'artifact')
        @self.app.route('/receipt', apply=[p1, p2])
        def receipt(): return 'ok'
        self.assertBody('ok', '/receipt')
        before = list(log)
        route = self.app.router.match(
            {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/receipt'})[0]
        self.app.reset(route)
        log.clear()
        self.assertBody('ok', '/receipt')
        self.assertEqual(before, log)

    def test_skip_route_plugin_by_instance_keeps_same_named_global(self):
        # Temporarily disabling one local layer of a named plugin must not
        # disable the shared global plugin carrying the same name.
        log = []
        g = self.app.install(RecordPlugin('access', log, 'global'))
        local = RecordPlugin('access', log, 'local')
        @self.app.route('/other', apply=[local], skip=[local])
        def other(): return 'other'
        self.assertBody('other', '/other')
        labels = [label for _, label in log]
        self.assertNotIn('local', labels)
        self.assertIn('global', labels)

    def test_skip_by_name_only_affects_global_plugins(self):
        # A name in the skiplist silences global plugins of that name, but
        # must not silence an explicitly opted-in route plugin.
        log = []
        g = self.app.install(RecordPlugin('access', log, 'global'))
        local = RecordPlugin('access', log, 'local')
        @self.app.route('/other', apply=[local], skip=['access'])
        def other(): return 'other'
        self.assertBody('other', '/other')
        labels = [label for _, label in log]
        self.assertIn('local', labels)
        self.assertNotIn('global', labels)

    def test_same_named_plugins_record_only_completed_stages(self):
        # A failing inner layer must not produce a success record, and the
        # same failure must not be turned into a successful receipt.
        log = []
        p1 = RecordPlugin('access', log, 'accepted')
        p2 = RecordPlugin('access', log, 'artifact', fail=True)
        @self.app.route('/receipt', apply=[p1, p2])
        def receipt(): return 'ok'
        self.assertStatus(500, '/receipt')
        self.assertIn(('error', 'artifact'), log)
        self.assertIn(('error', 'accepted'), log)
        self.assertNotIn(('done', 'artifact'), log)
        self.assertNotIn(('done', 'accepted'), log)

    def test_reset_single_route_keeps_other_chains_cached(self):
        # With many unrelated routes present, reloading one route must not
        # rebuild the plugin chains of the unrelated routes.
        class CountingPlugin(object):
            name = 'counter'

            def __init__(self, tag):
                self.tag = tag
                self.applied = 0

            def apply(self, callback, route):
                self.applied += 1
                tag = self.tag

                def wrapper(*a, **ka):
                    return callback(*a, **ka) + tag
                return wrapper

        def make(tag):
            @self.app.route('/r%s' % tag, apply=[CountingPlugin(tag)])
            def r(): return 'r%s' % tag
            return r
        for tag in range(20):
            make(str(tag))
        for tag in range(20):
            self.assertBody('r%s%s' % (tag, tag), '/r%s' % tag)
        def find_route(path):
            return self.app.router.match(
                {'REQUEST_METHOD': 'GET', 'PATH_INFO': path})[0]
        route_plugins = [find_route('/r%s' % t).plugins[0] for t in range(20)]
        self.assertTrue(all(p.applied == 1 for p in route_plugins))
        target = find_route('/r7')
        other = find_route('/r3')
        target_plugin = target.plugins[0]
        other_plugin = other.plugins[0]
        self.app.reset(target)
        self.assertIsInstance(target, Route)
        self.assertEqual(2, target_plugin.applied)
        self.assertEqual(1, other_plugin.applied)
        self.assertBody('r33', '/r3')
        self.assertBody('r77', '/r7')
        self.assertEqual(1, other_plugin.applied)

    def test_same_named_global_plugins_both_applied(self):
        # Distinct global plugin instances sharing a name are both applied.
        g1 = self.app.install(MyPlugin())
        g1.add_content = ';one'
        g1.name = 'dup'
        g2 = self.app.install(MyPlugin())
        g2.add_content = ';two'
        g2.name = 'dup'
        @self.app.route('/a')
        def a(): return 'plugin'
        self.assertBody('plugin;two;one', '/a')

    def test_json_plugin_catches_httpresponse(self):
        @self.app.get('/return')
        def _():
            return HTTPResponse({'test': 'ko'}, 402)
        @self.app.get('/raise')
        def _():
            raise HTTPResponse({'test': 'ko2'}, 402)

        self.assertBody(json_dumps({'test': 'ko'}), '/return')
        self.assertBody(json_dumps({'test': 'ko2'}), '/raise')


class TestPluginAPI(tools.ServerTestBase):

    def setUp(self):
        super(TestPluginAPI, self).setUp()
        @self.app.route('/', test='plugin.cfg')
        def test(**args):
            return ', '.join('%s:%s' % (k,v) for k,v in args.items())

    def test_callable(self):
        def plugin(func):
            def wrapper(*a, **ka):
                return func(test='me', *a, **ka) + '; tail'
            return wrapper
        self.app.install(plugin)
        self.assertBody('test:me; tail', '/')


    def test_apply(self):
        class Plugin(object):
            def apply(self, func, route):
                def wrapper(*a, **ka):
                    return func(test=route.config['test'], *a, **ka) + '; tail'
                return wrapper
            def __call__(self, func):
                raise AssertionError("Plugins must not be called "\
                                     "if they implement 'apply'")
        self.app.install(Plugin())
        self.assertBody('test:plugin.cfg; tail', '/')

    def test_instance_method_wrapper(self):
        class Plugin(object):
            api=2
            def apply(self, callback, route):
                return self.b
            def b(self): return "Hello"
        self.app.install(Plugin())
        self.assertBody('Hello', '/')

    def test_setup(self):
        class Plugin(object):
            def __call__(self, func): return func
            def setup(self, app): self.app = app
        plugin = self.app.install(Plugin())
        self.assertEqual(getattr(plugin, 'app', None), self.app)

    def test_close(self):
        class Plugin(object):
            def __call__(self, func): return func
            def close(self): self.closed = True
        plugin = self.app.install(Plugin())
        plugin2 = self.app.install(Plugin())
        self.app.uninstall(plugin)
        self.assertTrue(getattr(plugin, 'closed', False))
        self.app.close()
        self.assertTrue(getattr(plugin2, 'closed', False))
