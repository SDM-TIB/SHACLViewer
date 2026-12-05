import os
import tempfile
import urllib.error
from urllib.parse import urlsplit

from SPARQLWrapper import SPARQLWrapper, JSON
from flask import Blueprint, Flask, abort, current_app, jsonify, render_template, request
from rdflib.plugins.sparql.parser import parseQuery

from shaclviewer.shacl import prettify_graph
from shaclviewer.shacl.ShapeParser import ShapeParser, SHAPE_FILE_EXTENSIONS

bp = Blueprint(
    'shaclviewer', __name__,
    template_folder='templates',
    static_folder='static',
    static_url_path='/static',  # served below the blueprint's url_prefix
)

DEFAULT_SHAPES_DIR = '/shapes'
DEFAULT_OUTPUT_DIR = os.path.join(tempfile.gettempdir(), 'shaclviewer-output')
DEFAULT_ENDPOINT_TIMEOUT = 60  # seconds

# The shaclAPI reads many more parameters than the viewer needs. They control,
# e.g., the config file to load (any JSON file on the server), the memory
# and parallelism of the validation, and what is written to disk. Only the
# parameters in _CLIENT_PARAMS are taken from the client; the others are
# set by the server. Everything else the client sends is dropped.
_CLIENT_PARAMS = ('external_endpoint', 'query', 'targetShape')
_SERVER_PARAMS = {'backend': 'travshacl', 'output_format': 'test'}


def _shapes_dir():
    return os.path.realpath(current_app.config['SHACLVIEWER_SHAPES_DIR'])


def _resolve_shapes_path(path):
    """Resolve a user-supplied sub-path under the shapes directory, rejecting
    any attempt (e.g. via '../') to escape outside of it."""
    shapes_dir = _shapes_dir()
    try:
        candidate = os.path.realpath(os.path.join(shapes_dir, (path or '').strip('/')))
    except ValueError:  # e.g., an embedded null byte
        abort(400)
    if candidate != shapes_dir and not candidate.startswith(shapes_dir + os.sep):
        abort(400)
    return candidate


@bp.before_request
def _run_access_check():
    check = current_app.config.get('SHACLVIEWER_ACCESS_CHECK')
    if check is not None:
        return check()


# Requests that change something or make the server send requests (POST) must
# carry this header, which the pages of the viewer always send (see
# REQUEST_HEADERS in graph_shared.js). A page of another origin cannot make a
# browser send it with a form, and sending it with fetch() or XMLHttpRequest
# requires a CORS preflight, which the viewer does not answer. This protects
# against requests that a third-party page makes with the cookies of the user,
# provided that the host application does not allow other origins via CORS.
CSRF_HEADER = ('X-Requested-With', 'XMLHttpRequest')


@bp.before_request
def _check_csrf():
    if request.method not in ('GET', 'HEAD', 'OPTIONS') \
            and request.headers.get(CSRF_HEADER[0]) != CSRF_HEADER[1]:
        abort(403)


def _normalize_endpoint(url):
    return url.strip().rstrip('/')


def _allowed_endpoints():
    """The endpoints the client may choose from as list, or None if the
    configuration does not enumerate them (no restriction or a callable)."""
    allowed = current_app.config['SHACLVIEWER_ALLOWED_ENDPOINTS']
    if allowed is None or callable(allowed):
        return None
    return [allowed] if isinstance(allowed, str) else list(allowed)


def _check_endpoint(url):
    """Abort unless the server may query the SPARQL endpoint `url`.

    The endpoint is chosen by the client, so the server would otherwise send
    requests to any address it can reach, e.g., services in its internal
    network. Only http(s) URLs are accepted and, if the application is
    configured with `allowed_endpoints`, only those.
    """
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        abort(400)
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError for an invalid port
    except ValueError:
        abort(400)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        abort(400)

    allowed = current_app.config['SHACLVIEWER_ALLOWED_ENDPOINTS']
    if allowed is None:
        return
    if callable(allowed):
        permitted = bool(allowed(url))
    else:
        permitted = _normalize_endpoint(url) in {_normalize_endpoint(a) for a in _allowed_endpoints()}
    if not permitted:
        abort(403)


def _is_select_query(query):
    """Return True only if `query` is a single, syntactically valid SPARQL
    SELECT query.

    SPARQLWrapper decides based on the query text whether to send a request
    to the query or the update endpoint, so forwarding unchecked queries
    would let a client modify the data of the endpoint (e.g., `DROP ALL`).
    Parsing with the SPARQL grammar is exact: updates, other query forms, and
    anything appended to a SELECT query (e.g., `; DROP ALL`) are rejected.
    """
    try:
        return parseQuery(query)[1].name == 'SelectQuery'
    except Exception:
        return False


def _shaclapi():
    """The API of the shaclAPI. It is imported when it is needed for the first time.

    Importing it creates multiprocessing primitives, which fixes the start method of
    multiprocessing for the whole process. If that happened when the viewer is imported,
    the application that the viewer is mounted into could no longer choose the start
    method (multiprocessing.set_start_method() would raise a RuntimeError).
    """
    from shaclapi import api
    return api


def _is_shape_file(path):
    return os.path.isfile(path) and os.path.splitext(path)[1].lower() in SHAPE_FILE_EXTENSIONS


def _shape_schema_path(request_path):
    """Resolve the `path` parameter to a directory that contains shapes, as
    the views of the graphs need it; the response is 404 for anything else
    (a path that does not exist, a file, or a directory without shapes)."""
    shapes_path = _resolve_shapes_path(request_path)
    if not any(_is_shape_file(os.path.join(root, file))
               for root, _, files in os.walk(shapes_path) for file in files):
        abort(404)
    return shapes_path


def _canonical_path(resolved):
    """The path of a resolved directory relative to the shapes directory, in
    the form used in URLs (e.g., '/LUBM'; '/' for the shapes directory).

    The value of the `path` parameter must not be used to build pages or links:
    it is not normalized, so '/LUBM"><img src=x onerror=...>/../LUBM' is
    accepted as the existing directory '/LUBM', yet contains whatever the
    sender of the link put into it. This value is derived from the directory
    that was resolved and thus only contains the names of existing directories.
    """
    relative = os.path.relpath(resolved, _shapes_dir())
    return '/' if relative == '.' else '/' + relative.replace(os.sep, '/')


def _shaclapi_params():
    """Build the parameters for the shaclAPI from the request.

    The client names the shape schema by its path relative to the shapes
    directory (parameter `path`) and chooses the endpoint, the target query,
    and the target shape. All other parameters, including the absolute
    locations of the schema and the output, are set by the server.
    """
    path = request.form.get('path')
    if path is None:
        abort(400)
    params = {key: value for key, value in request.form.items() if key in _CLIENT_PARAMS}
    if 'query' in params and not _is_select_query(params['query']):
        abort(400)
    if 'external_endpoint' in params:
        _check_endpoint(params['external_endpoint'])
    params.update(_SERVER_PARAMS)
    params['schemaDir'] = _resolve_shapes_path(path)
    params['outputDirectory'] = current_app.config['SHACLVIEWER_OUTPUT_DIR']
    return params


def _graph_to_json(graph):
    """Serialize a parsed SHACL graph to a JSON-safe list of dicts.

    This replaces the Jinja2 loop-based data-injection that previously built
    JS arrays inline in the templates.  The result is embedded as a JSON data
    island (<script type="application/json">) that graph_2d.js / graph_3d.js
    read with JSON.parse() — keeping all data-wrangling out of the templates.
    """
    return [
        {
            "id":          node.id,
            "targetQuery": node.targetQuery,
            "prefixes":    node.prefixes,
            "targetDef":   node.targetDef,
            "constraints": [
                {
                    "path":     c.path,
                    "pathURL":  c.pathURL,
                    "min":      str(c.min),
                    "max":      str(c.max),
                    # Python None / the string "None" both become JSON null so
                    # the JS side can do  `constraint.shapeRef === null`
                    "shapeRef": None if (c.shapeRef is None or str(c.shapeRef) == "None")
                                     else c.shapeRef,
                }
                for c in node.constraints
            ],
        }
        for node in graph
    ]


@bp.route("/graph3d")
def graph3d():
    shapes_path = _shape_schema_path(request.args.get('path'))
    shape_parser = ShapeParser()
    graph = shape_parser.parse_shapes_from_dir(shapes_path + '/')
    prettify_graph(graph)

    return render_template(
        'shaclviewer/graph_3d.jinja2',
        graph_json=_graph_to_json(graph),
        path=_canonical_path(shapes_path),
        endpoints=_allowed_endpoints(),
    )


@bp.route("/graph2d")
def graph2d():
    shapes_path = _shape_schema_path(request.args.get('path'))
    shape_parser = ShapeParser()
    graph = shape_parser.parse_shapes_from_dir(shapes_path + '/')
    prettify_graph(graph)

    return render_template(
        'shaclviewer/graph_2d.jinja2',
        graph_json=_graph_to_json(graph),
        path=_canonical_path(shapes_path),
        endpoints=_allowed_endpoints(),
    )


@bp.route("/")
def home_page():
    shapes_path = _resolve_shapes_path(request.args.get('path'))
    if not os.path.isdir(shapes_path):
        abort(404)
    path = _canonical_path(shapes_path).rstrip('/')

    data = []
    for name in sorted(os.listdir(shapes_path)):
        directory = os.path.join(shapes_path, name)
        if name.startswith('.') or not os.path.isdir(directory):
            continue
        entries = [os.path.join(directory, entry) for entry in sorted(os.listdir(directory))
                   if not entry.startswith('.')]
        shape_files = [entry for entry in entries if _is_shape_file(entry)]
        folders = [entry for entry in entries if os.path.isdir(entry)]
        if shape_files:
            is_network, count = True, len(shape_files)
        elif folders:
            is_network, count = False, len(folders)
        else:  # neither shapes nor folders to look into
            continue
        data.append({
            "isNetwork": is_network,
            "name": name,
            "dir": path + "/" + name,
            "filecount": count
        })

    return render_template('shaclviewer/home.jinja2', data=data)


@bp.route('/validation', methods=['POST'])
def validation_shacl_api():
    params = _shaclapi_params()  # before the import: a bad request does not need the shaclAPI
    return _shaclapi().validation_and_statistics(params)


@bp.route('/reduce', methods=['POST'])
def reduce_shacl_api():
    params = _shaclapi_params()
    node_order = _shaclapi().only_reduce_shape_schema(params)
    return jsonify({'shapes': node_order})


@bp.route('/dataNode', methods=['POST'])
def get_data_node():
    query = request.form.get('query')
    endpoint = request.form.get('endpoint')
    if query is None or endpoint is None:
        return jsonify({})
    _check_endpoint(endpoint)
    if not _is_select_query(query):
        abort(400)
    sparql = SPARQLWrapper(endpoint)
    sparql.setQuery(query)
    sparql.setReturnFormat(JSON)
    timeout = current_app.config['SHACLVIEWER_ENDPOINT_TIMEOUT']
    if timeout:
        sparql.setTimeout(int(timeout))
    try:
        results = sparql.queryAndConvert()
    except TimeoutError:
        abort(504)
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):  # urllib wraps the timeout of connecting
            abort(504)
        raise
    return jsonify(results)


def init_app(app, url_prefix='/shaclviewer', shapes_dir=None, output_dir=None, allowed_endpoints=None,
             access_check=None, endpoint_timeout=None):
    """Mount the SHACLViewer into an existing Flask application.

    :param app: the Flask application to register the viewer with
    :param url_prefix: the URL below which the viewer is served; use '/' to
                       serve it at the root of the application
    :param shapes_dir: directory containing the SHACL shape schemas to
                       visualize; defaults to the environment variable
                       SHACLVIEWER_SHAPES_DIR or, if unset, '/shapes'
    :param output_dir: directory the shaclAPI may write its output to;
                       defaults to the environment variable
                       SHACLVIEWER_OUTPUT_DIR or, if unset, a directory in
                       the system's temporary directory
    :param allowed_endpoints: the SPARQL endpoints the viewer may query, as
                       list of URLs (compared without trailing slash) or as
                       function that takes a URL and returns whether it is
                       allowed. If None, any http(s) endpoint is allowed,
                       so the server can be made to send requests to any
                       address it can reach. Defaults to the comma-separated
                       URLs in the environment variable
                       SHACLVIEWER_ALLOWED_ENDPOINTS, if set and not empty.
    :param endpoint_timeout: how long, in seconds, the server waits for a
                       SPARQL endpoint when it queries the data of a node, for
                       connecting and again for each further piece of the
                       answer; 0 means no limit. Defaults to the environment
                       variable SHACLVIEWER_ENDPOINT_TIMEOUT or, if unset,
                       60. It does not apply to the validation, which the
                       shaclAPI runs without a time limit.
    :param access_check: function without arguments that is called before
                       every request to the viewer (pages, API, and static
                       files). It works like a Flask `before_request`
                       function: return None to let the request pass, or
                       return a response (e.g., a redirect to a login page)
                       or call abort() to stop it. Without it, the viewer is
                       as public as the application it is mounted into.
    """
    # explicit argument > value already in app.config > environment > default
    for key, value, env, default in (
            ('SHACLVIEWER_SHAPES_DIR', shapes_dir, 'SHACLVIEWER_SHAPES_DIR', DEFAULT_SHAPES_DIR),
            ('SHACLVIEWER_OUTPUT_DIR', output_dir, 'SHACLVIEWER_OUTPUT_DIR', DEFAULT_OUTPUT_DIR),
    ):
        if value is not None:
            app.config[key] = value
        else:
            app.config.setdefault(key, os.environ.get(env, default))
    if allowed_endpoints is not None:
        app.config['SHACLVIEWER_ALLOWED_ENDPOINTS'] = allowed_endpoints
    elif 'SHACLVIEWER_ALLOWED_ENDPOINTS' not in app.config:
        from_env = os.environ.get('SHACLVIEWER_ALLOWED_ENDPOINTS', '')
        app.config['SHACLVIEWER_ALLOWED_ENDPOINTS'] = [e.strip() for e in from_env.split(',') if e.strip()] or None
    if endpoint_timeout is not None:
        app.config['SHACLVIEWER_ENDPOINT_TIMEOUT'] = endpoint_timeout
    elif 'SHACLVIEWER_ENDPOINT_TIMEOUT' not in app.config:
        try:
            app.config['SHACLVIEWER_ENDPOINT_TIMEOUT'] = int(
                os.environ.get('SHACLVIEWER_ENDPOINT_TIMEOUT', DEFAULT_ENDPOINT_TIMEOUT))
        except ValueError:
            raise ValueError('SHACLVIEWER_ENDPOINT_TIMEOUT must be a number of seconds') from None
    if access_check is not None:
        app.config['SHACLVIEWER_ACCESS_CHECK'] = access_check
    app.register_blueprint(bp, url_prefix=url_prefix)


def create_app(**config):
    """Create a standalone Flask application serving only the SHACLViewer.

    Keyword arguments (`shapes_dir`, `output_dir`, `allowed_endpoints`,
    `access_check`, `endpoint_timeout`) are passed to `init_app`.
    """
    # The blueprint ships its own static files, so the app needs none.
    app = Flask(__name__, static_folder=None)
    init_app(app, url_prefix='/', **config)
    return app
