from apiflask import Schema
from apiflask.fields import String

from .schemas import Foo


def test_output_without_body_does_not_serialize(app, client):
    class NoDump(Schema):
        name = String()

        def dump(self, *args, **kwargs):
            raise AssertionError('The output schema should not be serialized.')

    @app.get('/no-content')
    @app.output(NoDump, status_code=204)
    def no_content():
        return {'name': 'foo'}, {'X-Custom': 'yes'}

    @app.get('/returned-no-content')
    @app.output(NoDump)
    def returned_no_content():
        return {'name': 'foo'}, 204

    @app.get('/not-modified')
    @app.output(NoDump)
    def not_modified():
        return {'name': 'foo'}, 304, {'X-Custom': 'yes'}

    @app.get('/head')
    @app.output(NoDump)
    def head():
        return {'name': 'foo'}

    @app.get('/body')
    @app.output(Foo)
    def body():
        return {'name': 'foo'}, 201, {'X-Custom': 'yes'}

    rv = client.get('/no-content')
    assert rv.status_code == 204
    assert rv.data == b''
    assert rv.headers['X-Custom'] == 'yes'
    assert 'Content-Type' not in rv.headers

    rv = client.get('/returned-no-content')
    assert rv.status_code == 204
    assert rv.data == b''

    rv = client.get('/not-modified')
    assert rv.status_code == 304
    assert rv.data == b''
    assert rv.headers['X-Custom'] == 'yes'

    rv = client.head('/head')
    assert rv.status_code == 200
    assert rv.data == b''
    assert rv.headers['Content-Type'] == 'application/json'

    rv = client.get('/body')
    assert rv.status_code == 201
    assert rv.json == {'id': 123, 'name': 'foo'}
    assert rv.headers['X-Custom'] == 'yes'
