import json
import time
import urllib

from datasette import hookimpl
from datasette.database import QueryInterrupted
from datasette.utils import (
    detect_json1,
    escape_sqlite,
    sqlite3,
)

# Suggesting facets for a page can take at most this many multiples of
# the facet_suggest_time_limit_ms setting in total, see #862
SUGGEST_TOTAL_TIME_LIMIT_MULTIPLE = 10


def _parse_in_filter_values(value):
    """Parse the values in a ``column__in`` query argument.

    The filter itself accepts either a comma-separated list or a JSON array.
    Facet navigation needs to rewrite one value inside that same argument, so
    keep the parsing rules aligned with ``InFilter``.
    """
    text = str(value)
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return parsed
    return [item.strip() for item in text.split(",")]


def _encode_in_filter_values(values, original_value):
    if (
        str(original_value).startswith("[")
        or any(value is None for value in values)
        or any(isinstance(value, str) and "," in value for value in values)
    ):
        return json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return ",".join(str(value) for value in values)


def facet_canonical_filter_key(column):
    # Arguments whose names begin with "_" are not treated as ordinary table
    # filters unless they contain a "__" lookup suffix.
    return f"{column}__exact" if column.startswith("_") else column


def facet_filter_key_matches(key, column):
    if column.startswith("_"):
        return key.startswith(f"{column}__")
    return key == column or key.startswith(f"{column}__")


def _facet_selection_tokens(query_pairs, column):
    """Return the positive values selected for one facet column.

    A value of ``None`` represents a SQL NULL selected through ``__isnull`` or
    a JSON ``null`` inside ``__in``.
    """
    tokens = []
    null_selected = False
    canonical_key = facet_canonical_filter_key(column)
    exact_keys = {canonical_key, f"{column}__exact"}
    for key, value in query_pairs:
        if key in exact_keys:
            tokens.append(("value", str(value)))
        elif key == f"{column}__in":
            for item in _parse_in_filter_values(value):
                if item is None:
                    null_selected = True
                    tokens.append(("null", None))
                else:
                    tokens.append(("value", str(item)))
        elif key == f"{column}__isnull":
            null_selected = True
            tokens.append(("null", None))
    return tokens, null_selected


def facet_selection_is_multi_value(query_pairs, column):
    tokens, _ = _facet_selection_tokens(query_pairs, column)
    return len({(kind, value) for kind, value in tokens}) > 1


def start_suggest_deadline(ds, facet_instances):
    """
    Start the clock on the total time allowed for suggesting facets for a
    page, sharing a single deadline across all of the facet instances.
    """
    time_limit_ms = ds.setting("facet_suggest_time_limit_ms")
    if not time_limit_ms:
        # 0 means no per-query suggestion limit, so no total limit either
        return
    deadline = (
        time.monotonic() + SUGGEST_TOTAL_TIME_LIMIT_MULTIPLE * time_limit_ms / 1000
    )
    for facet in facet_instances:
        facet.suggest_deadline = deadline


def load_facet_configs(request, table_config):
    # Given a request and the configuration for a table, return
    # a dictionary of selected facets, their lists of configs and for each
    # config whether it came from the request or the metadata.
    #
    #   return {type: [
    #       {"source": "metadata", "config": config1},
    #       {"source": "request", "config": config2}]}
    facet_configs = {}
    table_config = table_config or {}
    table_facet_configs = table_config.get("facets", [])
    for facet_config in table_facet_configs:
        if isinstance(facet_config, str):
            type = "column"
            facet_config = {"simple": facet_config}
        else:
            assert (
                len(facet_config.values()) == 1
            ), "Metadata config dicts should be {type: config}"
            type, facet_config = next(iter(facet_config.items()))
            if isinstance(facet_config, str):
                facet_config = {"simple": facet_config}
        facet_configs.setdefault(type, []).append(
            {"source": "metadata", "config": facet_config}
        )
    qs_pairs = urllib.parse.parse_qs(request.query_string, keep_blank_values=True)
    for key, values in qs_pairs.items():
        if key == "_facet" or key.startswith("_facet_"):
            # Figure out the facet type
            if key == "_facet":
                type = "column"
            elif key.startswith("_facet_"):
                type = key[len("_facet_") :]
            for value in values:
                # The value is the facet_config - either JSON or not
                facet_config = (
                    json.loads(value) if value.startswith("{") else {"simple": value}
                )
                facet_configs.setdefault(type, []).append(
                    {"source": "request", "config": facet_config}
                )
    return facet_configs


@hookimpl
def register_facet_classes():
    classes = [ColumnFacet, DateFacet]
    if detect_json1():
        classes.append(ArrayFacet)
    return classes


class Facet:
    type = None
    # How many rows to consider when suggesting facets:
    suggest_consider = 1000
    # time.monotonic() value after which suggest() should stop considering
    # further columns, or None for no deadline. Shared by every facet
    # instance on a page, see start_suggest_deadline()
    suggest_deadline = None

    def __init__(
        self,
        ds,
        request,
        database,
        sql=None,
        table=None,
        params=None,
        table_config=None,
        row_count=None,
        scope_builder=None,
    ):
        assert table or sql, "Must provide either table= or sql="
        self.ds = ds
        self.request = request
        self.database = database
        # For foreign key expansion. Can be None for e.g. stored SQL queries:
        self.table = table
        self.sql = sql or f"select * from {escape_sqlite(table)}"
        self.params = params or []
        self.table_config = table_config
        # row_count can be None, in which case we calculate it ourselves:
        self.row_count = row_count
        # Optional callable(column) -> (sql, params) which builds the base
        # query with the filters belonging to that facet's own column removed.
        # The table view supplies this for multi-value facet navigation.
        self.scope_builder = scope_builder

    # The facet time limit settings can shorten sql_time_limit_ms, but a
    # facet query never runs for longer than a regular query

    @property
    def time_limit_ms(self):
        return self.ds.capped_time_limit_ms(self.ds.setting("facet_time_limit_ms"))

    @property
    def suggest_time_limit_ms(self):
        return self.ds.capped_time_limit_ms(
            self.ds.setting("facet_suggest_time_limit_ms")
        )

    def get_configs(self):
        configs = load_facet_configs(self.request, self.table_config)
        return configs.get(self.type) or []

    def get_querystring_pairs(self):
        # ?_foo=bar&_foo=2&empty= becomes:
        # [('_foo', 'bar'), ('_foo', '2'), ('empty', '')]
        return urllib.parse.parse_qsl(self.request.query_string, keep_blank_values=True)

    def get_facet_size(self):
        facet_size = self.ds.setting("default_facet_size")
        max_returned_rows = self.ds.setting("max_returned_rows")
        table_facet_size = None
        if self.table:
            config_facet_size = (
                self.ds.config.get("databases", {})
                .get(self.database, {})
                .get("tables", {})
                .get(self.table, {})
                .get("facet_size")
            )
            if config_facet_size:
                table_facet_size = config_facet_size
        custom_facet_size = self.request.args.get("_facet_size")
        if custom_facet_size:
            if custom_facet_size == "max":
                facet_size = max_returned_rows
            elif custom_facet_size.isdigit():
                facet_size = int(custom_facet_size)
            else:
                # Invalid value, ignore it
                custom_facet_size = None
        if table_facet_size and not custom_facet_size:
            if table_facet_size == "max":
                facet_size = max_returned_rows
            else:
                facet_size = table_facet_size
        return min(facet_size, max_returned_rows)

    def facet_base_query(self, column):
        if self.scope_builder is not None:
            return self.scope_builder(column)
        return self.sql, self.params

    async def suggest(self):
        return []

    def suggest_time_exceeded(self):
        """
        True if the page has used up its total time budget for suggesting
        facets. suggest() implementations should check this before running
        the query for each column and stop if it returns True.
        """
        return (
            self.suggest_deadline is not None
            and time.monotonic() >= self.suggest_deadline
        )

    async def facet_results(self):
        # returns ([results], [timed_out])
        # TODO: Include "hideable" with each one somehow, which indicates if it was
        # defined in metadata (in which case you cannot turn it off)
        raise NotImplementedError

    async def get_columns(self, sql, params=None):
        # Detect column names using the "limit 0" trick
        results = await self.ds.execute(
            self.database, f"select * from ({sql}) limit 0", params or []
        )
        return list(results.columns.names)


class ColumnFacet(Facet):
    type = "column"

    async def suggest(self):
        row_count = await self.get_row_count()
        columns = await self.get_columns(self.sql, self.params)
        facet_size = self.get_facet_size()
        suggested_facets = []
        already_enabled = [c["config"]["simple"] for c in self.get_configs()]
        for column in columns:
            if self.suggest_time_exceeded():
                break
            if column in already_enabled:
                continue
            suggested_facet_sql = f"""
                with limited as (select * from ({self.sql}) limit {self.suggest_consider})
                select {escape_sqlite(column)} as value, count(*) as n from limited
                where value is not null
                group by value
                limit {facet_size + 1}
            """
            distinct_values = None
            try:
                distinct_values = await self.ds.execute(
                    self.database,
                    suggested_facet_sql,
                    self.params,
                    truncate=False,
                    custom_time_limit=self.suggest_time_limit_ms,
                )
                num_distinct_values = len(distinct_values)
                if (
                    1 < num_distinct_values < row_count
                    and num_distinct_values <= facet_size
                    # And at least one has n > 1
                    and any(r["n"] > 1 for r in distinct_values)
                ):
                    suggested_facets.append(
                        {
                            "name": column,
                            "toggle_url": self.ds.absolute_url(
                                self.request,
                                self.ds.urls.modify(
                                    self.request, add={"_facet": column}
                                ),
                            ),
                        }
                    )
            except QueryInterrupted:
                continue
        return suggested_facets

    async def get_row_count(self):
        if self.row_count is None:
            self.row_count = (
                await self.ds.execute(
                    self.database,
                    f"select count(*) from (select * from ({self.sql}) limit {self.suggest_consider})",
                    self.params,
                )
            ).rows[0][0]
        return self.row_count

    async def facet_results(self):
        facet_results = []
        facets_timed_out = []

        qs_pairs = self.get_querystring_pairs()

        facet_size = self.get_facet_size()
        for source_and_config in self.get_configs():
            config = source_and_config["config"]
            source = source_and_config["source"]
            column = config.get("column") or config["simple"]
            multi_value_selection = facet_selection_is_multi_value(
                qs_pairs, column
            )
            if multi_value_selection:
                # A multi-value condition on this same facet must not narrow
                # the facet's own candidate list. Counts still include every
                # filter from the other facets and dimensions.
                base_sql, base_params = self.facet_base_query(column)
                include_null_bucket = True
            else:
                base_sql, base_params = self.sql, self.params
                include_null_bucket = False
            facet_sql = """
                select {col} as value, count(*) as count from (
                    {sql}
                )
                {null_filter}
                group by {col} order by count desc, value limit {limit}
            """.format(
                col=escape_sqlite(column),
                sql=base_sql,
                null_filter=""
                if include_null_bucket
                else f"where {escape_sqlite(column)} is not null",
                limit=facet_size + 1,
            )
            try:
                facet_rows_results = await self.ds.execute(
                    self.database,
                    facet_sql,
                    base_params,
                    truncate=False,
                    custom_time_limit=self.time_limit_ms,
                )
                facet_results_values = []
                facet_results.append(
                    {
                        "name": column,
                        "type": self.type,
                        "hideable": source != "metadata",
                        "toggle_url": self.ds.urls.modify(
                            self.request, remove={"_facet": column}
                        ),
                        "results": facet_results_values,
                        "truncated": len(facet_rows_results) > facet_size,
                    }
                )
                facet_rows = facet_rows_results.rows[:facet_size]
                if self.table:
                    # Attempt to expand foreign keys into labels
                    values = [row["value"] for row in facet_rows]
                    expanded = await self.ds.expand_foreign_keys(
                        self.request.actor, self.database, self.table, column, values
                    )
                else:
                    expanded = {}
                selection_tokens, null_selected = _facet_selection_tokens(
                    qs_pairs, column
                )
                selected_values = {
                    value for kind, value in selection_tokens if kind == "value"
                }
                for row in facet_rows:
                    row_value = row["value"]
                    selected = (
                        row_value is None and null_selected
                    ) or (
                        row_value is not None
                        and str(row_value) in selected_values
                    )
                    if selected:
                        toggle_path = self._selected_value_toggle_path(
                            column, row_value, qs_pairs
                        )
                    else:
                        toggle_path = self._unselected_value_toggle_path(
                            column, row_value, qs_pairs
                        )
                    facet_results_values.append(
                        {
                            "value": row_value,
                            "label": self._facet_label(
                                column, row_value, expanded
                            ),
                            "count": row["count"],
                            "toggle_url": self.ds.absolute_url(
                                self.request, toggle_path
                            ),
                            "selected": selected,
                        }
                    )
            except QueryInterrupted:
                facets_timed_out.append(column)

        return facet_results, facets_timed_out

    def _facet_label(self, column, value, expanded):
        if value is None:
            return None
        return expanded.get((column, value), value)

    def _selected_value_toggle_path(self, column, value, query_pairs):
        """Remove one selected value from a facet's current selection."""
        canonical_key = facet_canonical_filter_key(column)
        remove = ["_next"]
        add = None

        if value is None:
            for key, query_value in query_pairs:
                if key == f"{column}__isnull":
                    remove.append((key, query_value))
            for key, raw_value in query_pairs:
                if key != f"{column}__in":
                    continue
                items = _parse_in_filter_values(raw_value)
                if not any(item is None for item in items):
                    continue
                remaining = [item for item in items if item is not None]
                remove.append((key, raw_value))
                if remaining:
                    add = {key: _encode_in_filter_values(remaining, raw_value)}
        else:
            value_text = str(value)
            for key, query_value in query_pairs:
                if key in {canonical_key, f"{column}__exact"} and str(
                    query_value
                ) == value_text:
                    remove.append((key, query_value))

            for key, raw_value in query_pairs:
                if key != f"{column}__in":
                    continue
                items = _parse_in_filter_values(raw_value)
                if not any(
                    item is not None and str(item) == value_text for item in items
                ):
                    continue
                remaining = [
                    item
                    for item in items
                    if not (item is not None and str(item) == value_text)
                ]
                remove.append((key, raw_value))
                if remaining:
                    add = {key: _encode_in_filter_values(remaining, raw_value)}

        return self.ds.urls.modify(self.request, remove=remove, add=add)

    def _unselected_value_toggle_path(self, column, value, query_pairs):
        """Switch this facet to one candidate while preserving other facets."""
        remove = ["_next"]
        removed_keys = set()
        for key, _ in query_pairs:
            if facet_filter_key_matches(key, column) and key not in removed_keys:
                remove.append(key)
                removed_keys.add(key)

        if value is None:
            add = {f"{column}__isnull": "1"}
        else:
            add = {facet_canonical_filter_key(column): str(value)}
        return self.ds.urls.modify(self.request, remove=remove, add=add)


class ArrayFacet(Facet):
    type = "array"

    def _is_json_array_of_strings(self, json_string):
        try:
            array = json.loads(json_string)
        except ValueError:
            return False
        for item in array:
            if not isinstance(item, str):
                return False
        return True

    async def suggest(self):
        columns = await self.get_columns(self.sql, self.params)
        suggested_facets = []
        already_enabled = [c["config"]["simple"] for c in self.get_configs()]
        for column in columns:
            if self.suggest_time_exceeded():
                break
            if column in already_enabled:
                continue
            # Is every value in this column either null or a JSON array?
            suggested_facet_sql = """
                with limited as (select * from ({sql}) limit {suggest_consider})
                select distinct json_type({column})
                from limited
                where {column} is not null and {column} != ''
            """.format(
                column=escape_sqlite(column),
                sql=self.sql,
                suggest_consider=self.suggest_consider,
            )
            try:
                results = await self.ds.execute(
                    self.database,
                    suggested_facet_sql,
                    self.params,
                    truncate=False,
                    custom_time_limit=self.suggest_time_limit_ms,
                    log_sql_errors=False,
                )
                types = tuple(r[0] for r in results.rows)
                if types in (("array",), ("array", None)):
                    # Now check that first 100 arrays contain only strings
                    first_100 = [
                        v[0]
                        for v in await self.ds.execute(
                            self.database,
                            (
                                f"select {escape_sqlite(column)} from ({self.sql}) "
                                f"where {escape_sqlite(column)} is not null "
                                f"and {escape_sqlite(column)} != '' "
                                f"and json_array_length({escape_sqlite(column)}) > 0 "
                                "limit 100"
                            ),
                            self.params,
                            truncate=False,
                            custom_time_limit=self.suggest_time_limit_ms,
                            log_sql_errors=False,
                        )
                    ]
                    if first_100 and all(
                        self._is_json_array_of_strings(r) for r in first_100
                    ):
                        suggested_facets.append(
                            {
                                "name": column,
                                "type": "array",
                                "toggle_url": self.ds.absolute_url(
                                    self.request,
                                    self.ds.urls.modify(
                                        self.request, add={"_facet_array": column}
                                    ),
                                ),
                            }
                        )
            except (QueryInterrupted, sqlite3.OperationalError):
                continue
        return suggested_facets

    async def facet_results(self):
        # self.configs should be a plain list of columns
        facet_results = []
        facets_timed_out = []

        facet_size = self.get_facet_size()
        for source_and_config in self.get_configs():
            config = source_and_config["config"]
            source = source_and_config["source"]
            column = config.get("column") or config["simple"]
            # https://github.com/simonw/datasette/issues/448
            facet_sql = f"""
                with inner as ({self.sql}),
                deduped_array_items as (
                    select
                        distinct j.value,
                        inner.*
                    from
                        json_each([inner].{escape_sqlite(column)}) j
                        join inner
                )
                select
                    value as value,
                    count(*) as count
                from
                    deduped_array_items
                group by
                    value
                order by
                    count(*) desc, value limit {facet_size + 1}
            """
            try:
                facet_rows_results = await self.ds.execute(
                    self.database,
                    facet_sql,
                    self.params,
                    truncate=False,
                    custom_time_limit=self.time_limit_ms,
                )
                facet_results_values = []
                facet_results.append(
                    {
                        "name": column,
                        "type": self.type,
                        "results": facet_results_values,
                        "hideable": source != "metadata",
                        "toggle_url": self.ds.urls.modify(
                            self.request, remove={"_facet_array": column}
                        ),
                        "truncated": len(facet_rows_results) > facet_size,
                    }
                )
                facet_rows = facet_rows_results.rows[:facet_size]
                pairs = self.get_querystring_pairs()
                for row in facet_rows:
                    value = str(row["value"])
                    selected = (f"{column}__arraycontains", value) in pairs
                    if selected:
                        toggle_path = self.ds.urls.modify(
                            self.request,
                            remove=[(f"{column}__arraycontains", value), "_next"],
                        )
                    else:
                        toggle_path = self.ds.urls.modify(
                            self.request,
                            add={f"{column}__arraycontains": value},
                            remove="_next",
                        )
                    facet_results_values.append(
                        {
                            "value": value,
                            "label": value,
                            "count": row["count"],
                            "toggle_url": self.ds.absolute_url(
                                self.request, toggle_path
                            ),
                            "selected": selected,
                        }
                    )
            except QueryInterrupted:
                facets_timed_out.append(column)

        return facet_results, facets_timed_out


class DateFacet(Facet):
    type = "date"

    async def suggest(self):
        columns = await self.get_columns(self.sql, self.params)
        already_enabled = [c["config"]["simple"] for c in self.get_configs()]
        suggested_facets = []
        for column in columns:
            if self.suggest_time_exceeded():
                break
            if column in already_enabled:
                continue
            # Does this column contain any dates in the first 100 rows?
            suggested_facet_sql = """
                select date({column}) from (
                    select * from ({sql}) limit 100
                ) where {column} glob "????-??-*"
            """.format(column=escape_sqlite(column), sql=self.sql)
            try:
                results = await self.ds.execute(
                    self.database,
                    suggested_facet_sql,
                    self.params,
                    truncate=False,
                    custom_time_limit=self.suggest_time_limit_ms,
                    log_sql_errors=False,
                )
                values = tuple(r[0] for r in results.rows)
                if any(values):
                    suggested_facets.append(
                        {
                            "name": column,
                            "type": "date",
                            "toggle_url": self.ds.absolute_url(
                                self.request,
                                self.ds.urls.modify(
                                    self.request, add={"_facet_date": column}
                                ),
                            ),
                        }
                    )
            except (QueryInterrupted, sqlite3.OperationalError):
                continue
        return suggested_facets

    async def facet_results(self):
        facet_results = []
        facets_timed_out = []
        args = dict(self.get_querystring_pairs())
        facet_size = self.get_facet_size()
        for source_and_config in self.get_configs():
            config = source_and_config["config"]
            source = source_and_config["source"]
            column = config.get("column") or config["simple"]
            # TODO: does this query break if inner sql produces value or count columns?
            facet_sql = """
                select date({col}) as value, count(*) as count from (
                    {sql}
                )
                where date({col}) is not null
                group by date({col}) order by count desc, value limit {limit}
            """.format(col=escape_sqlite(column), sql=self.sql, limit=facet_size + 1)
            try:
                facet_rows_results = await self.ds.execute(
                    self.database,
                    facet_sql,
                    self.params,
                    truncate=False,
                    custom_time_limit=self.time_limit_ms,
                )
                facet_results_values = []
                facet_results.append(
                    {
                        "name": column,
                        "type": self.type,
                        "results": facet_results_values,
                        "hideable": source != "metadata",
                        "toggle_url": self.ds.urls.modify(
                            self.request, remove={"_facet_date": column}
                        ),
                        "truncated": len(facet_rows_results) > facet_size,
                    }
                )
                facet_rows = facet_rows_results.rows[:facet_size]
                for row in facet_rows:
                    selected = str(args.get(f"{column}__date")) == str(row["value"])
                    if selected:
                        toggle_path = self.ds.urls.modify(
                            self.request,
                            remove=[(f"{column}__date", row["value"]), "_next"],
                        )
                    else:
                        toggle_path = self.ds.urls.modify(
                            self.request,
                            add={f"{column}__date": row["value"]},
                            remove="_next",
                        )
                    facet_results_values.append(
                        {
                            "value": row["value"],
                            "label": row["value"],
                            "count": row["count"],
                            "toggle_url": self.ds.absolute_url(
                                self.request, toggle_path
                            ),
                            "selected": selected,
                        }
                    )
            except QueryInterrupted:
                facets_timed_out.append(column)

        return facet_results, facets_timed_out
