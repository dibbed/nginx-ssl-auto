"""
Core functionality for Nginx SSL Auto.

This module contains the main functions for setting up and managing SSL certificates
using Let's Encrypt and Nginx.
"""

import os
import re
import shutil
import subprocess
import tempfile
import stat
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict

from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()


class Config:
    """Configuration class to manage environment variables with defaults."""

    # Nginx configuration paths
    NGINX_SITES_AVAILABLE = os.getenv(
        "NGINX_SITES_AVAILABLE", "/etc/nginx/sites-available"
    )
    NGINX_SITES_ENABLED = os.getenv("NGINX_SITES_ENABLED", "/etc/nginx/sites-enabled")

    # Let's Encrypt configuration
    LETSENCRYPT_EMAIL_DOMAIN = os.getenv("LETSENCRYPT_EMAIL_DOMAIN", "admin")
    LETSENCRYPT_WEBROOT = os.getenv("LETSENCRYPT_WEBROOT", "/var/www/html")

    # SSL configuration
    SSL_PROTOCOLS = os.getenv("SSL_PROTOCOLS", "TLSv1.2 TLSv1.3")
    SSL_CIPHERS = os.getenv("SSL_CIPHERS", "HIGH:!aNULL:!MD5")

    # Default ports
    DEFAULT_HTTP_PORT = int(os.getenv("DEFAULT_HTTP_PORT", "80"))
    DEFAULT_HTTPS_PORT = int(os.getenv("DEFAULT_HTTPS_PORT", "443"))

    # System commands
    SUDO_COMMAND = os.getenv("SUDO_COMMAND", "sudo")
    APT_GET_COMMAND = os.getenv("APT_GET_COMMAND", "apt-get")
    SYSTEMCTL_COMMAND = os.getenv("SYSTEMCTL_COMMAND", "systemctl")

    # Timeout settings
    PORT_TEST_TIMEOUT = int(os.getenv("PORT_TEST_TIMEOUT", "10"))


_LOCAL_CONFIG_LOCK = threading.Lock()


@contextmanager
def _configuration_lock(directory):
    # All cooperating writers of a sites-available directory share the same
    # directory-inode lock, even when invoked by different Unix users.
    if not _LOCAL_CONFIG_LOCK.acquire(blocking=False):
        raise RuntimeError("Another Nginx configuration operation is active")
    fd = None
    try:
        if os.name == "posix":
            import fcntl
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another Nginx configuration operation is active") from exc
        yield
    finally:
        if fd is not None:
            os.close(fd)
        _LOCAL_CONFIG_LOCK.release()


class SSLCertificateManager:
    """Main class for managing SSL certificates."""

    def __init__(self, domain_name: str, forward_port: int):
        """
        Initialize SSL Certificate Manager.

        Args:
            domain_name: The domain name to manage SSL for
            forward_port: The port to forward traffic to
        """
        self.domain_name = domain_name
        self._backup_dir = None
        self._original_paths = {}
        self.forward_port = forward_port
        self.conf_file = f"{Config.NGINX_SITES_AVAILABLE}/{domain_name}.conf"
        self.symlink = f"{Config.NGINX_SITES_ENABLED}/{domain_name}.conf"

    def _install_tool(self, tool_name: str, install_command: str) -> None:
        """Install a required tool using package manager."""
        subprocess.run([Config.SUDO_COMMAND, Config.APT_GET_COMMAND, "update"], check=True)
        subprocess.run([Config.SUDO_COMMAND] + install_command.split(), check=True)

    def _check_tools(self) -> Dict[str, Any]:
        """Check if required tools are installed."""
        required_tools = {
            "nginx": "Nginx",
            "certbot": "Certbot",
        }
        for tool, name in required_tools.items():
            if not shutil.which(tool):
                try:
                    self._install_tool(name, f"{Config.APT_GET_COMMAND} install -y {tool}")
                except (OSError, subprocess.SubprocessError) as exc:
                    return {"mode": False, "error": f"Unable to install {name}: {exc}"}
                return {
                    "mode": False,
                    "error": f"{name} is not installed on your system. Please install it and try again.",
                }
        return {"mode": True}

    def _validate_domain_name(self, domain: str) -> Dict[str, Any]:
        """Validate domain name format."""
        valid = isinstance(domain, str) and len(domain) <= 253 and re.fullmatch(
            r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}", domain
        )
        if not valid:
            return {"mode": False, "error": "Invalid domain name. Please enter in the format 'example.com'."}
        return {"mode": True}

    def _sudo(self, *args):
        subprocess.run([Config.SUDO_COMMAND, *args], check=True)

    def _snapshot(self):
        """Capture regular files and symlinks before the first mutation."""
        self._backup_dir = tempfile.mkdtemp(prefix="nginx-ssl-auto-")
        self._original_paths = {}
        try:
            for index, target in enumerate((self.conf_file, self.symlink)):
                try:
                    mode = os.lstat(target).st_mode
                except FileNotFoundError:
                    self._original_paths[target] = None
                    continue
                if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    raise ValueError(f"Refusing non-file configuration path: {target}")
                saved = os.path.join(self._backup_dir, str(index))
                self._sudo("cp", "-a", "--", target, saved)
                self._original_paths[target] = saved
        except BaseException:
            self._discard_snapshot()
            raise

    def _discard_snapshot(self):
        if self._backup_dir:
            shutil.rmtree(self._backup_dir)
        self._backup_dir = None
        self._original_paths = {}

    def _rollback(self) -> None:
        """Restore the pre-operation state, never blindly delete existing files."""
        if self._backup_dir is None:
            return
        errors = []
        for target, saved in self._original_paths.items():
            try:
                self._sudo("rm", "-f", "--", target)
                if saved is not None:
                    self._sudo("cp", "-a", "--", saved, target)
            except Exception as exc:
                errors.append(str(exc))
        if not errors:
            try:
                self._sudo("nginx", "-t")
                self._sudo(Config.SYSTEMCTL_COMMAND, "reload", "nginx")
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError(f"Rollback incomplete; recovery files retained at {self._backup_dir}: {errors}")
        self._discard_snapshot()

    def _write_config(self, content):
        # Unique staging files avoid the old shared temp_nginx.conf race.
        fd, local_path = tempfile.mkstemp(prefix="nginx-ssl-auto-", suffix=".conf")
        remote_path = None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            candidate = subprocess.check_output(
                [Config.SUDO_COMMAND, "mktemp", self.conf_file + ".tmp.XXXXXXXX"],
                text=True,
            ).strip()
            if not candidate.startswith(self.conf_file + ".tmp.") or os.path.dirname(candidate) != os.path.dirname(self.conf_file):
                raise RuntimeError("Unexpected Nginx staging path")
            remote_path = candidate
            self._sudo("install", "-m", "0644", "--", local_path, remote_path)
            self._sudo("mv", "-T", "--", remote_path, self.conf_file)
            remote_path = None
        finally:
            os.unlink(local_path)
            if remote_path:
                self._sudo("rm", "-f", "--", remote_path)

    def _transaction(self, steps):
        try:
            with _configuration_lock(os.path.dirname(self.conf_file)):
                return self._locked_transaction(steps)
        except (OSError, RuntimeError) as exc:
            return {"mode": False, "error": f"Cannot acquire configuration transaction: {exc}"}

    def _locked_transaction(self, steps):
        try:
            self._snapshot()
        except Exception as exc:
            return {"mode": False, "error": f"Cannot snapshot Nginx configuration: {exc}"}
        try:
            for step in steps:
                result = step()
                if not result["mode"]:
                    raise RuntimeError(result["error"])
        except BaseException as exc:
            try:
                self._rollback()
            except Exception as recovery_error:
                return {"mode": False, "error": f"{exc}; {recovery_error}"}
            if isinstance(exc, KeyboardInterrupt):
                raise
            return {"mode": False, "error": str(exc)}
        self._discard_snapshot()
        return {"mode": True}

    def _create_initial_nginx_conf(self) -> Dict[str, Any]:
        """Create initial Nginx configuration without SSL."""
        config_content = f"""server {{
		listen {Config.DEFAULT_HTTP_PORT};
		listen [::]:{Config.DEFAULT_HTTP_PORT};
		server_name {self.domain_name};
		location /.well-known/acme-challenge/ {{
			root {Config.LETSENCRYPT_WEBROOT};
		}}
		location / {{
			proxy_pass http://127.0.0.1:{self.forward_port};
			proxy_set_header Host $host;
			proxy_set_header X-Real-IP $remote_addr;
			proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
			proxy_set_header X-Forwarded-Proto $scheme;
		}}
	}}
	"""
        try:
            self._write_config(config_content)
            self._sudo("ln", "-sfnT", "--", self.conf_file, self.symlink)
            self._sudo("nginx", "-t")
            self._sudo(Config.SYSTEMCTL_COMMAND, "reload", "nginx")
        except Exception as exc:
            return {"mode": False, "error": f"Error creating initial Nginx configuration: {exc}"}
        return {"mode": True}

    def _obtain_ssl_certificate(self) -> Dict[str, Any]:
        """Obtain SSL certificate from Let's Encrypt."""
        try:
            subprocess.run(
                [
                    Config.SUDO_COMMAND,
                    "mkdir",
                    "-p",
                    f"{Config.LETSENCRYPT_WEBROOT}/.well-known/acme-challenge",
                ],
                check=True,
            )
            subprocess.run(
                [
                    Config.SUDO_COMMAND,
                    "certbot",
                    "certonly",
                    "--webroot",
                    "-w",
                    Config.LETSENCRYPT_WEBROOT,
                    "-d",
                    self.domain_name,
                    "--agree-tos",
                    "--email",
                    f"{Config.LETSENCRYPT_EMAIL_DOMAIN}@{self.domain_name}",
                    "--non-interactive",
                ],
                check=True,
            )
        except (subprocess.SubprocessError, OSError):
            return {"mode": False, "error": "Error obtaining SSL certificate."}
        return {"mode": True}

    def _create_final_nginx_conf(self, ssl_redirect: bool = True) -> Dict[str, Any]:
        """Create final Nginx configuration with SSL."""
        config_content = f"""server {{
		listen {Config.DEFAULT_HTTP_PORT};
		listen [::]:{Config.DEFAULT_HTTP_PORT};
		server_name {self.domain_name};
		location /.well-known/acme-challenge/ {{
            root {Config.LETSENCRYPT_WEBROOT};
        }}
        location / {{
            {"return 301 https://$host$request_uri;" if ssl_redirect else f"proxy_pass http://127.0.0.1:{self.forward_port};"}
        }}
	}}
	server {{
		listen {Config.DEFAULT_HTTPS_PORT} ssl;
		listen [::]:{Config.DEFAULT_HTTPS_PORT} ssl;
		server_name {self.domain_name};
		ssl_certificate /etc/letsencrypt/live/{self.domain_name}/fullchain.pem;
		ssl_certificate_key /etc/letsencrypt/live/{self.domain_name}/privkey.pem;
		ssl_trusted_certificate /etc/letsencrypt/live/{self.domain_name}/chain.pem;
		ssl_protocols {Config.SSL_PROTOCOLS};
		ssl_ciphers {Config.SSL_CIPHERS};
		location / {{
			proxy_pass http://127.0.0.1:{self.forward_port};
			proxy_set_header Host $host;
			proxy_set_header X-Real-IP $remote_addr;
			proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
			proxy_set_header X-Forwarded-Proto $scheme;
		}}
	}}
	"""
        try:
            self._write_config(config_content)
            self._sudo("nginx", "-t")
            self._sudo(Config.SYSTEMCTL_COMMAND, "reload", "nginx")
        except Exception as exc:
            return {"mode": False, "error": f"Error creating final Nginx configuration: {exc}"}
        return {"mode": True}

    def _test_port_forward(self) -> Dict[str, Any]:
        """Test port connection."""
        try:
            response = subprocess.check_output(
                [
                    "curl",
                    "--write-out",
                    "%{http_code}",
                    "--silent",
                    "--output",
                    "/dev/null",
                    "--connect-timeout",
                    str(Config.PORT_TEST_TIMEOUT),
                    f"http://127.0.0.1:{self.forward_port}",
                ],
                timeout=Config.PORT_TEST_TIMEOUT,
            )
            if response.decode().strip() != "200":
                return {
                    "mode": False,
                    "error": f"Port {self.forward_port} is not responding correctly.",
                }
        except (subprocess.SubprocessError, OSError):
            return {
                "mode": False,
                "error": f"Port {self.forward_port} is not accessible or has timed out.",
            }
        return {"mode": True}

    def setup_ssl_certificate(
        self, ssl_redirect: bool = True, test_port: bool = False
    ) -> Dict[str, Any]:
        """
        Set up SSL certificate for the domain.

        Args:
            ssl_redirect: Whether to redirect HTTP to HTTPS
            test_port: Whether to test the forward port before setup

        Returns:
            Dictionary with success status and error message if applicable
        """
        result = self._validate_domain_name(self.domain_name)
        if not result["mode"]:
            return result
        if type(self.forward_port) is not int or not 1 <= self.forward_port <= 65535:
            return {"mode": False, "error": "Invalid forward port (expected 1–65535)."}
        result = self._check_tools()
        if not result["mode"]:
            return result

        if test_port:
            result = self._test_port_forward()
            if not result["mode"]:
                return result

        return self._transaction([
            self._create_initial_nginx_conf,
            self._obtain_ssl_certificate,
            lambda: self._create_final_nginx_conf(ssl_redirect),
        ])

    def remove_ssl_certificate(self) -> Dict[str, Any]:
        """
        Remove SSL certificate and Nginx configuration for the domain.

        Returns:
            Dictionary with success status and message
        """

        result = self._validate_domain_name(self.domain_name)
        if not result["mode"]:
            return result

        def delete_nginx_config():
            try:
                for target in (self.symlink, self.conf_file):
                    self._sudo("rm", "-f", "--", target)
                self._sudo("nginx", "-t")
                self._sudo(Config.SYSTEMCTL_COMMAND, "reload", "nginx")
            except (subprocess.SubprocessError, OSError) as exc:
                return {"mode": False, "error": f"Error deleting Nginx configuration: {exc}"}
            return {"mode": True}

        def delete_ssl_certificate():
            try:
                self._sudo("certbot", "delete", "--cert-name", self.domain_name, "-n")
            except (subprocess.SubprocessError, OSError) as exc:
                return {"mode": False, "error": f"Error deleting SSL certificate: {exc}"}
            return {"mode": True}

        result = self._transaction([delete_nginx_config, delete_ssl_certificate])
        if not result["mode"]:
            return result

        return {
            "mode": True,
            "message": f"Domain {self.domain_name} and its SSL settings have been successfully removed.",
        }


def setup_ssl_certificate(
    domain_name: str,
    forward_port: int,
    ssl_redirect: bool = True,
    test_port: bool = False,
) -> Dict[str, Any]:
    """
    Set up SSL certificate for a domain using Let's Encrypt and Nginx.

    Args:
        domain_name: The domain name to set up SSL for
        forward_port: The port to forward traffic to
        ssl_redirect: Whether to redirect HTTP to HTTPS
        test_port: Whether to test the forward port before setup

    Returns:
        Dictionary with success status and error message if applicable
    """
    manager = SSLCertificateManager(domain_name, forward_port)
    return manager.setup_ssl_certificate(ssl_redirect, test_port)


def remove_ssl_certificate(domain_name: str) -> Dict[str, Any]:
    """
    Remove SSL certificate and Nginx configuration for a domain.

    Args:
        domain_name: The domain name to remove SSL for

    Returns:
        Dictionary with success status and message
    """
    # We need a forward_port for the manager, but it's not used for removal
    # Using a default value of 80
    manager = SSLCertificateManager(domain_name, 80)
    return manager.remove_ssl_certificate()


def check_ssl_expiry(domain_name: str) -> Dict[str, Any]:
    """
    Check the expiration of an SSL certificate using the OpenSSL command-line tool.

    Args:
        domain_name (str): The domain name (e.g., example.com)

    Returns:
        dict: Includes the status of the check and certificate validity
            - success (bool): True if the check was successful, False if an error occurred
            - is_active (bool, optional): True if the certificate is still valid, False if it has expired
            - error (str, optional): Error message in case of failure
    """
    if not SSLCertificateManager(domain_name, 80)._validate_domain_name(domain_name)["mode"]:
        return {"success": False, "error": "Invalid domain name."}
    cert_path = f"/etc/letsencrypt/live/{domain_name}/fullchain.pem"

    try:
        # Run openssl command to get the expiration date
        result = subprocess.check_output(
            ["openssl", "x509", "-in", cert_path, "-noout", "-enddate"],
            stderr=subprocess.STDOUT,
        ).decode("utf-8")

        # Extract the expiration date from the output
        expiry_date_str = result.split("=", 1)[1].strip() if "=" in result else ""
        expiry_date = datetime.strptime(expiry_date_str, "%b %d %H:%M:%S %Y GMT")

        # Compare with the current date
        current_date = datetime.now(timezone.utc).replace(tzinfo=None)
        is_active = expiry_date >= current_date

        return {"success": True, "is_active": is_active}

    except FileNotFoundError:
        return {
            "success": False,
            "error": "OpenSSL tool is not installed on the system. Please install it.",
        }
    except subprocess.CalledProcessError:
        return {
            "success": False,
            "error": f"Certificate file not found or unreadable at {cert_path}",
        }
    except ValueError:
        return {
            "success": False,
            "error": "Error parsing the certificate expiration date.",
        }
    except Exception as e:
        return {
            "success": False,
            "error": f"Unexpected error: {str(e)}",
        }
