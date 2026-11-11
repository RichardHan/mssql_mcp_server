"""Test database configuration and environment variable handling."""
import json
import os
from unittest.mock import patch

import pytest

from mssql_mcp_server.server import (
    build_connection_config,
    get_all_connections,
    get_connection_config,
    get_db_config,
    is_multi_host,
    validate_table_name,
)


class TestDatabaseConfiguration:
    """Test database configuration from environment variables."""
    
    def test_default_configuration(self):
        """Test default configuration values."""
        with patch.dict(os.environ, {
                'MSSQL_USER': 'testuser',
                'MSSQL_PASSWORD': 'testpass',
                'MSSQL_DATABASE': 'testdb'
        }, clear=True):
            config = get_db_config()
            assert config['server'] == 'localhost'
            assert config['user'] == 'testuser'
            assert config['password'] == 'testpass'
            assert config['database'] == 'testdb'
            assert 'port' not in config
            assert config['timeout'] == 300
            assert config['encryption'] == 'off'
            assert 'encrypt' not in config
    
    def test_custom_server_and_port(self):
        """Test custom server and port configuration."""
        with patch.dict(os.environ, {
                'MSSQL_SERVER': 'custom-server.com',
                'MSSQL_PORT': '1433',
                'MSSQL_USER': 'testuser',
                'MSSQL_PASSWORD': 'testpass',
                'MSSQL_DATABASE': 'testdb'
        }):
            config = get_db_config()
            assert config['server'] == 'custom-server.com'
            assert config['port'] == 1433
    
    def test_invalid_port(self):
        """Test invalid port handling."""
        with patch.dict(os.environ, {
                'MSSQL_PORT': 'invalid',
                'MSSQL_USER': 'testuser',
                'MSSQL_PASSWORD': 'testpass',
                'MSSQL_DATABASE': 'testdb'
        }):
            config = get_db_config()
            assert 'port' not in config  # Invalid port should be ignored
    
    def test_azure_sql_configuration(self):
        """Test Azure SQL automatic encryption configuration."""
        with patch.dict(os.environ, {
                'MSSQL_SERVER': 'myserver.database.windows.net',
                'MSSQL_USER': 'testuser',
                'MSSQL_PASSWORD': 'testpass',
                'MSSQL_DATABASE': 'testdb'
        }):
            config = get_db_config()
            assert config['encryption'] == 'require'
            assert config['tds_version'] == '7.4'
            assert config['server'].startswith('myserver.database.windows.net')
            assert 'TrustServerCertificate=no' in config['server']
            assert config['timeout'] == 300
            assert 'encrypt' not in config
    
    def test_localdb_configuration(self):
        """Test LocalDB connection string conversion."""
        with patch.dict(os.environ, {
                'MSSQL_SERVER': '(localdb)\\MSSQLLocalDB',
                'MSSQL_DATABASE': 'testdb',
                'MSSQL_WINDOWS_AUTH': 'true'
        }):
            config = get_db_config()
            assert config['server'] == '.\\MSSQLLocalDB'
            assert 'user' not in config
            assert 'password' not in config
    
    def test_windows_authentication(self):
        """Test Windows authentication configuration."""
        with patch.dict(os.environ, {
                'MSSQL_SERVER': 'localhost',
                'MSSQL_DATABASE': 'testdb',
                'MSSQL_WINDOWS_AUTH': 'true'
        }):
            config = get_db_config()
            assert 'user' not in config
            assert 'password' not in config
    
    def test_missing_required_config_sql_auth(self):
        """Test missing required configuration for SQL authentication."""
        with (
            patch.dict(os.environ, {
                'MSSQL_SERVER': 'localhost'
            }, clear=True),
            pytest.raises(ValueError, match="Missing required database configuration"),
        ):
            get_db_config()
    
    def test_missing_database_windows_auth(self):
        """Test missing database for Windows authentication."""
        with (
            patch.dict(os.environ, {
                'MSSQL_WINDOWS_AUTH': 'true'
            }, clear=True),
            pytest.raises(ValueError, match="Missing required database configuration"),
        ):
            get_db_config()
    
    def test_encryption_settings(self):
        """Test various encryption settings."""
        # Non-Azure with encryption
        with patch.dict(os.environ, {
            'MSSQL_SERVER': 'localhost',
            'MSSQL_ENCRYPT': 'true',
            'MSSQL_USER': 'testuser',
            'MSSQL_PASSWORD': 'testpass',
            'MSSQL_DATABASE': 'testdb'
        }):
            config = get_db_config()
            assert config['encryption'] == 'require'
            assert 'TrustServerCertificate=yes' in config['server']
            assert 'encrypt' not in config
        
        # Non-Azure without encryption (default)
        with patch.dict(os.environ, {
            'MSSQL_SERVER': 'localhost',
            'MSSQL_USER': 'testuser',
            'MSSQL_PASSWORD': 'testpass',
            'MSSQL_DATABASE': 'testdb'
        }, clear=True):
            config = get_db_config()
            assert config['encryption'] == 'off'
            assert config['timeout'] == 300
            assert 'encrypt' not in config


class TestTableNameValidation:
    """Test SQL table name validation and escaping."""
    
    def test_valid_table_names(self):
        """Test validation of valid table names."""
        valid_names = [
            'users',
            'UserAccounts',
            'user_accounts',
            'table123',
            'dbo.users',
            'schema_name.table_name'
        ]
        
        for name in valid_names:
            escaped = validate_table_name(name)
            assert escaped is not None
            assert '[' in escaped and ']' in escaped
    
    def test_invalid_table_names(self):
        """Test rejection of invalid table names."""
        invalid_names = [
            'users; DROP TABLE users',  # SQL injection
            'users OR 1=1',              # SQL injection
            'users--',                   # SQL comment
            'users/*comment*/',          # SQL comment
            'users\'',                   # Quote
            'users"',                    # Double quote
            'schema.name.table',         # Too many dots
            'user@table',                # Invalid character
            'user#table',                # Invalid character
            '',                          # Empty
            '.',                         # Just dot
            '..',                        # Double dot
        ]
        
        for name in invalid_names:
            with pytest.raises(ValueError, match="Invalid table name"):
                validate_table_name(name)
    
    def test_table_name_escaping(self):
        """Test proper escaping of table names."""
        assert validate_table_name('users') == '[users]'
        assert validate_table_name('dbo.users') == '[dbo].[users]'
        assert validate_table_name('my_table_123') == '[my_table_123]'


class TestBuildConnectionConfig:
    """Test build_connection_config() for individual connection dicts."""

    def test_basic_sql_auth(self):
        """Test basic SQL authentication connection config."""
        cfg = build_connection_config({
            "server": "myhost.example.com",
            "database": "mydb",
            "user": "admin",
            "password": "secret",
        })
        assert cfg["server"] == "myhost.example.com"
        assert cfg["database"] == "mydb"
        assert cfg["user"] == "admin"
        assert cfg["password"] == "secret"
        assert cfg["encryption"] == "off"
        assert cfg["timeout"] == 300
        assert "port" not in cfg
        assert "encrypt" not in cfg

    def test_port_is_parsed(self):
        """Test port is converted to int (JSON may give a string or a number)."""
        base = {"server": "host", "database": "db", "user": "u", "password": "p"}
        assert build_connection_config({**base, "port": "5000"})["port"] == 5000
        assert build_connection_config({**base, "port": 5000})["port"] == 5000

    def test_invalid_port_ignored(self):
        """Test invalid port values are ignored."""
        cfg = build_connection_config({
            "server": "host",
            "database": "db",
            "user": "u",
            "password": "p",
            "port": "not_a_number",
        })
        assert "port" not in cfg

    def test_windows_auth(self):
        """Test Windows authentication removes user/password."""
        cfg = build_connection_config({
            "server": "host",
            "database": "db",
            "windows_auth": "true",
        })
        assert "user" not in cfg
        assert "password" not in cfg
        assert cfg["database"] == "db"

    def test_windows_auth_json_bool(self):
        """JSON booleans are accepted as well as strings."""
        cfg = build_connection_config({"server": "host", "database": "db", "windows_auth": True})
        assert "user" not in cfg

    def test_windows_auth_missing_database(self):
        """Test Windows auth without database raises."""
        with pytest.raises(ValueError, match="Missing required database"):
            build_connection_config({"server": "host", "windows_auth": "true"})

    def test_sql_auth_missing_fields(self):
        """Test SQL auth missing user/password/database raises."""
        with pytest.raises(ValueError, match="Missing required database"):
            build_connection_config({"server": "host"})

    def test_azure_sql_encryption(self):
        """Test Azure SQL auto-encryption."""
        cfg = build_connection_config({
            "server": "myserver.database.windows.net",
            "database": "db",
            "user": "u",
            "password": "p",
        })
        assert cfg["tds_version"] == "7.4"
        assert cfg["encryption"] == "require"
        assert cfg["server"] == "myserver.database.windows.net;TrustServerCertificate=no"

    def test_explicit_encryption(self):
        """Test explicit encryption flag on non-Azure."""
        cfg = build_connection_config({
            "server": "host",
            "database": "db",
            "user": "u",
            "password": "p",
            "encrypt": True,
        })
        assert cfg["encryption"] == "require"
        assert cfg["server"] == "host;TrustServerCertificate=yes"
        assert "encrypt" not in cfg

    def test_trust_server_certificate_override(self):
        """An explicit trust setting wins over the default."""
        cfg = build_connection_config({
            "server": "host",
            "database": "db",
            "user": "u",
            "password": "p",
            "encrypt": "true",
            "trust_server_certificate": "false",
        })
        assert cfg["server"] == "host;TrustServerCertificate=no"

    def test_query_timeout(self):
        """Per-connection query timeout, with invalid values falling back to 300."""
        base = {"server": "host", "database": "db", "user": "u", "password": "p"}
        assert build_connection_config({**base, "query_timeout": "30"})["timeout"] == 30
        assert build_connection_config({**base, "query_timeout": "bad"})["timeout"] == 300

    def test_localdb_conversion(self):
        """Test LocalDB server name conversion."""
        cfg = build_connection_config({
            "server": "(localdb)\\MSSQLLocalDB",
            "database": "db",
            "windows_auth": "true",
        })
        assert cfg["server"] == ".\\MSSQLLocalDB"


class TestGetAllConnections:
    """Test get_all_connections() resolution logic."""

    def test_fallback_to_legacy_env_vars(self):
        """When no multi-host env vars set, falls back to get_db_config()."""
        with patch.dict(os.environ, {
            "MSSQL_USER": "u",
            "MSSQL_PASSWORD": "p",
            "MSSQL_DATABASE": "db",
        }, clear=True):
            conns = get_all_connections()
            assert list(conns) == ["default"]
            assert conns["default"]["user"] == "u"

    def test_indexed_env_vars_single_host(self):
        """Test MSSQL_HOST_1_* env vars produce one connection."""
        with patch.dict(os.environ, {
            "MSSQL_HOST_1_NAME": "prod",
            "MSSQL_HOST_1_SERVER": "prod.host",
            "MSSQL_HOST_1_DATABASE": "proddb",
            "MSSQL_HOST_1_USER": "admin",
            "MSSQL_HOST_1_PASSWORD": "s3cret",
        }, clear=True):
            conns = get_all_connections()
            assert set(conns.keys()) == {"prod"}
            assert conns["prod"]["server"] == "prod.host"
            assert conns["prod"]["user"] == "admin"

    def test_indexed_env_vars_multiple_hosts(self):
        """Test MSSQL_HOST_1_* + MSSQL_HOST_2_* produce two connections."""
        with patch.dict(os.environ, {
            "MSSQL_HOST_1_NAME": "prod",
            "MSSQL_HOST_1_SERVER": "prod.host",
            "MSSQL_HOST_1_DATABASE": "proddb",
            "MSSQL_HOST_1_USER": "admin",
            "MSSQL_HOST_1_PASSWORD": "s3cret",
            "MSSQL_HOST_2_NAME": "dev",
            "MSSQL_HOST_2_SERVER": "dev.host",
            "MSSQL_HOST_2_DATABASE": "devdb",
            "MSSQL_HOST_2_USER": "dev",
            "MSSQL_HOST_2_PASSWORD": "devpass",
        }, clear=True):
            conns = get_all_connections()
            assert set(conns.keys()) == {"prod", "dev"}
            assert conns["prod"]["server"] == "prod.host"
            assert conns["dev"]["database"] == "devdb"

    def test_indexed_env_vars_non_contiguous_indexes(self):
        """Indexes don't have to be 1,2,3 — gaps are fine."""
        with patch.dict(os.environ, {
            "MSSQL_HOST_5_NAME": "five",
            "MSSQL_HOST_5_SERVER": "h5",
            "MSSQL_HOST_5_DATABASE": "db5",
            "MSSQL_HOST_5_USER": "u",
            "MSSQL_HOST_5_PASSWORD": "p",
            "MSSQL_HOST_10_NAME": "ten",
            "MSSQL_HOST_10_SERVER": "h10",
            "MSSQL_HOST_10_DATABASE": "db10",
            "MSSQL_HOST_10_USER": "u",
            "MSSQL_HOST_10_PASSWORD": "p",
        }, clear=True):
            conns = get_all_connections()
            assert set(conns.keys()) == {"five", "ten"}

    def test_indexed_env_vars_with_optional_fields(self):
        """Test port, encrypt, trust and timeout suffixes are picked up."""
        with patch.dict(os.environ, {
            "MSSQL_HOST_1_NAME": "custom",
            "MSSQL_HOST_1_SERVER": "host",
            "MSSQL_HOST_1_DATABASE": "db",
            "MSSQL_HOST_1_USER": "u",
            "MSSQL_HOST_1_PASSWORD": "p",
            "MSSQL_HOST_1_PORT": "5000",
            "MSSQL_HOST_1_ENCRYPT": "true",
            "MSSQL_HOST_1_TRUST_SERVER_CERTIFICATE": "false",
            "MSSQL_HOST_1_QUERY_TIMEOUT": "45",
        }, clear=True):
            cfg = get_all_connections()["custom"]
            assert cfg["port"] == 5000
            assert cfg["encryption"] == "require"
            assert cfg["server"] == "host;TrustServerCertificate=no"
            assert cfg["timeout"] == 45

    def test_global_query_timeout_is_inherited(self):
        """Hosts without their own timeout inherit MSSQL_QUERY_TIMEOUT."""
        with patch.dict(os.environ, {
            "MSSQL_QUERY_TIMEOUT": "60",
            "MSSQL_HOST_1_NAME": "a",
            "MSSQL_HOST_1_DATABASE": "db",
            "MSSQL_HOST_1_USER": "u",
            "MSSQL_HOST_1_PASSWORD": "p",
            "MSSQL_HOST_2_NAME": "b",
            "MSSQL_HOST_2_DATABASE": "db",
            "MSSQL_HOST_2_USER": "u",
            "MSSQL_HOST_2_PASSWORD": "p",
            "MSSQL_HOST_2_QUERY_TIMEOUT": "10",
        }, clear=True):
            conns = get_all_connections()
            assert conns["a"]["timeout"] == 60
            assert conns["b"]["timeout"] == 10

    def test_indexed_env_vars_take_precedence_over_file(self, tmp_path):
        """MSSQL_HOST_* should win when both file and env vars are set."""
        fpath = tmp_path / "connections.json"
        fpath.write_text(json.dumps([{
            "name": "from_file",
            "server": "file.host",
            "database": "db",
            "user": "u",
            "password": "p",
        }]), encoding="utf-8")
        with patch.dict(os.environ, {
            "MSSQL_CONNECTIONS_FILE": str(fpath),
            "MSSQL_HOST_1_NAME": "from_env",
            "MSSQL_HOST_1_SERVER": "env.host",
            "MSSQL_HOST_1_DATABASE": "db",
            "MSSQL_HOST_1_USER": "u",
            "MSSQL_HOST_1_PASSWORD": "p",
        }, clear=True):
            conns = get_all_connections()
            assert "from_env" in conns
            assert "from_file" not in conns

    def test_file_based_config(self, tmp_path):
        """Test MSSQL_CONNECTIONS_FILE parsing."""
        fpath = tmp_path / "connections.json"
        fpath.write_text(json.dumps([{
            "name": "staging",
            "server": "staging.host",
            "database": "stgdb",
            "user": "stg",
            "password": "stgpass",
            "port": 1434,
        }]), encoding="utf-8")
        with patch.dict(os.environ, {"MSSQL_CONNECTIONS_FILE": str(fpath)}, clear=True):
            conns = get_all_connections()
            assert conns["staging"]["server"] == "staging.host"
            assert conns["staging"]["port"] == 1434

    def test_invalid_file_rejected(self, tmp_path):
        """A malformed connections file raises a clear error."""
        fpath = tmp_path / "connections.json"
        fpath.write_text("{not json", encoding="utf-8")
        with (
            patch.dict(os.environ, {"MSSQL_CONNECTIONS_FILE": str(fpath)}, clear=True),
            pytest.raises(ValueError, match="Invalid connections file"),
        ):
            get_all_connections()

    def test_empty_file_array_rejected(self, tmp_path):
        """An empty JSON array is not a valid configuration."""
        fpath = tmp_path / "connections.json"
        fpath.write_text("[]", encoding="utf-8")
        with (
            patch.dict(os.environ, {"MSSQL_CONNECTIONS_FILE": str(fpath)}, clear=True),
            pytest.raises(ValueError, match="non-empty JSON array"),
        ):
            get_all_connections()

    def test_duplicate_connection_names_rejected(self):
        """Duplicate names in indexed env vars should raise."""
        with (
            patch.dict(os.environ, {
                "MSSQL_HOST_1_NAME": "dup",
                "MSSQL_HOST_1_SERVER": "h1",
                "MSSQL_HOST_1_DATABASE": "db",
                "MSSQL_HOST_1_USER": "u",
                "MSSQL_HOST_1_PASSWORD": "p",
                "MSSQL_HOST_2_NAME": "dup",
                "MSSQL_HOST_2_SERVER": "h2",
                "MSSQL_HOST_2_DATABASE": "db",
                "MSSQL_HOST_2_USER": "u",
                "MSSQL_HOST_2_PASSWORD": "p",
            }, clear=True),
            pytest.raises(ValueError, match="Duplicate connection name"),
        ):
            get_all_connections()

    def test_missing_name_rejected(self):
        """Host entries without a NAME should raise."""
        with (
            patch.dict(os.environ, {
                "MSSQL_HOST_1_SERVER": "h1",
                "MSSQL_HOST_1_DATABASE": "db",
                "MSSQL_HOST_1_USER": "u",
                "MSSQL_HOST_1_PASSWORD": "p",
            }, clear=True),
            pytest.raises(ValueError, match="missing a valid 'name'"),
        ):
            get_all_connections()


class TestIsMultiHost:
    """Test is_multi_host() detection."""

    def test_single_host(self):
        with patch.dict(os.environ, {}, clear=True):
            assert is_multi_host() is False

    def test_multi_host_indexed_env_vars(self):
        with patch.dict(os.environ, {
            "MSSQL_HOST_1_NAME": "x",
            "MSSQL_HOST_1_SERVER": "h",
        }, clear=True):
            assert is_multi_host() is True

    def test_multi_host_file(self):
        with patch.dict(os.environ, {"MSSQL_CONNECTIONS_FILE": "/some/path"}, clear=True):
            assert is_multi_host() is True

    def test_legacy_env_vars_not_multi_host(self):
        """Plain MSSQL_SERVER/USER/etc. should NOT trigger multi-host."""
        with patch.dict(os.environ, {
            "MSSQL_SERVER": "localhost",
            "MSSQL_USER": "sa",
            "MSSQL_PASSWORD": "pass",
            "MSSQL_DATABASE": "db",
        }, clear=True):
            assert is_multi_host() is False


ALPHA_HOST_ENV = {
    "MSSQL_HOST_1_NAME": "alpha",
    "MSSQL_HOST_1_SERVER": "a.host",
    "MSSQL_HOST_1_DATABASE": "adb",
    "MSSQL_HOST_1_USER": "u",
    "MSSQL_HOST_1_PASSWORD": "p",
}


class TestGetConnectionConfig:
    """Test get_connection_config() name resolution."""

    def test_existing_connection(self):
        with patch.dict(os.environ, ALPHA_HOST_ENV, clear=True):
            cfg = get_connection_config("alpha")
            assert cfg["server"] == "a.host"

    def test_unknown_connection_raises(self):
        with (
            patch.dict(os.environ, ALPHA_HOST_ENV, clear=True),
            pytest.raises(ValueError, match="Unknown connection 'nope'"),
        ):
            get_connection_config("nope")
