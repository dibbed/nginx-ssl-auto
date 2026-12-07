"""Exercise real Nginx config validation, reload, rollback and process locking.

Uses only a temporary prefix and loopback high port. Does not issue certificates,
install packages, invoke sudo, or touch /etc/nginx or systemd.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from nginx_ssl_auto.core import Config, SSLCertificateManager, _configuration_lock


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]


def verify(nginx, root):
    available=root/"available"; enabled=root/"enabled"
    available.mkdir(); enabled.mkdir()
    port=free_port()
    cfg=root/"nginx.conf"
    cfg.write_text(f"""daemon off;
master_process on;
pid {root}/nginx.pid;
error_log {root}/error.log notice;
events {{ worker_connections 128; }}
http {{
    access_log off;
    client_body_temp_path {root}/body;
    proxy_temp_path {root}/proxy;
    fastcgi_temp_path {root}/fastcgi;
    uwsgi_temp_path {root}/uwsgi;
    scgi_temp_path {root}/scgi;
    include {enabled}/*.conf;
}}
""")
    m=SSLCertificateManager("example.test",3000)
    m.conf_file=str(available/"example.test.conf")
    m.symlink=str(enabled/"example.test.conf")
    def site(body):
        return f'server {{ listen 127.0.0.1:{port}; location / {{ return 200 "{body}"; }} }}\n'
    Path(m.conf_file).write_text(site("before"))
    Path(m.symlink).symlink_to(m.conf_file)
    command=[nginx,"-p",str(root)+"/","-c",str(cfg)]
    wrapper=root/"direct-exec"; wrapper.write_text('#!/bin/sh\nexec "$@"\n');wrapper.chmod(0o700)
    Config.SUDO_COMMAND=str(wrapper)
    original=m._sudo
    fail_reload=False
    actual_failed_reload=False
    def sudo(*args):
        nonlocal fail_reload, actual_failed_reload
        if args[:2]==("nginx","-t"):
            subprocess.run(command+["-t"],check=True,capture_output=True)
        elif args[:2]==(Config.SYSTEMCTL_COMMAND,"reload"):
            if fail_reload:
                fail_reload=False
                # A genuine command failure using an intentionally absent
                # isolated configuration, not the live system service.
                bad=subprocess.run([nginx,"-p",str(root)+"/","-c",str(root/"absent.conf"),"-s","reload"],capture_output=True)
                actual_failed_reload=bad.returncode!=0
                bad.check_returncode()
            subprocess.run(command+["-s","reload"],check=True,capture_output=True)
        else:
            original(*args)
    m._sudo=sudo
    def get_body(expected):
        end=time.monotonic()+8
        while time.monotonic()<end:
            try:
                with urlopen(f"http://127.0.0.1:{port}/",timeout=1) as r:
                    if r.read().decode()==expected:return
            except OSError:pass
            time.sleep(.1)
        raise AssertionError(f"Expected response {expected}")
    def write_and_reload(content):
        m._write_config(content)
        m._sudo("nginx","-t")
        m._sudo(Config.SYSTEMCTL_COMMAND,"reload","nginx")
        return {"mode":True}
    subprocess.run(command+["-t"],check=True,capture_output=True)
    proc=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        get_body("before")
        assert m._transaction([lambda:write_and_reload(site("after"))])=={"mode":True}
        get_body("after")
        previous=Path(m.conf_file).read_bytes()
        bad=m._transaction([lambda:write_and_reload("not_valid_nginx;\n")])
        assert bad["mode"] is False
        assert Path(m.conf_file).read_bytes()==previous and Path(m.symlink).is_symlink()
        get_body("after")
        fail_reload=True
        bad=m._transaction([lambda:write_and_reload(site("failed"))])
        assert bad["mode"] is False and actual_failed_reload
        assert Path(m.conf_file).read_bytes()==previous and Path(m.symlink).is_symlink()
        get_body("after")
        code="""import sys
from nginx_ssl_auto.core import _configuration_lock
try:
 with _configuration_lock(sys.argv[1]): pass
except RuntimeError: sys.exit(7)
"""
        with _configuration_lock(str(available)):
            blocked=subprocess.run([sys.executable,"-c",code,str(available)],cwd=Path(__file__).resolve().parents[1])
            assert blocked.returncode==7
        assert subprocess.run([sys.executable,"-c",code,str(available)],cwd=Path(__file__).resolve().parents[1]).returncode==0
        version=subprocess.run([nginx,"-v"],capture_output=True,text=True,check=True).stderr.strip()
        return {"nginx":version,"actual_http_response":True,"reload":True,"invalid_config_rollback":True,
                "failed_reload_command_rollback":True,"cross_process_lock":True,"certbot_live":False}
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:proc.wait(5)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx",required=True)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="nginx-audit-") as directory:
        print(json.dumps(verify(args.nginx,Path(directory)),indent=2))
