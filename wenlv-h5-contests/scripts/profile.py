#!/usr/bin/env python3
"""个人资料单独保管。命令行仅回显目录、绑定摘要和字段名。"""
import hashlib, getpass, json, os, re, sys, uuid, tempfile
from pathlib import Path
from types import SimpleNamespace
from ledger import private, require, identity

FIELDS = {"name":"报名姓名", "phone":"联系电话", "email":"报名邮箱", "address":"通讯地址", "id_number":"身份证号码"}
def account_hash(account):
    name=account.strip().casefold()
    require(re.fullmatch(r"[a-z0-9_.-]+:[^\s:]+",name), "需从登录会话取得服务名和当前账号")
    return hashlib.sha256(name.encode()).hexdigest()

def validate(data, *, allow_empty=False):
    require(isinstance(data,dict) and set(data)<=FIELDS.keys(),"只接受支持的报名字段")
    require(allow_empty or data, "更新时至少填写一项报名资料")
    require(all(isinstance(x,str) and x.strip() and len(x)<512 and x.isprintable() for x in data.values()),"资料有空白或异常字符")
    if "phone" in data:
        require(re.fullmatch(r"[+()0-9 -]{6,28}",data["phone"]), "请核实联系电话")
    if "email" in data:
        require(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",data["email"]),"请核实报名邮箱")
    if "id_number" in data:
        from datetime import datetime
        n=data["id_number"].upper()
        require(re.fullmatch(r"[0-9]{17}[0-9X]",n),"请核对证件格式")
        datetime.strptime(n[6:14],"%Y%m%d")
        total=sum(int(a)*b for a,b in zip(n,(7,9,10,5,8,4,2,1,6,3,7,9,10,5,8,4,2)))
        require("10X98765432"[total%11]==n[-1],"请核对证件校验位")

def atomic(path,raw):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name,path)
        finally:
            Path(f.name).unlink(missing_ok=True)

def access(home,account):
    require(home.is_absolute() and not home.is_symlink(),"目录不可为链接")
    return identity(SimpleNamespace(home=home.resolve(strict=True),account_sha256=account))[0]

def vault(home,create=False):
    from cryptography.fernet import Fernet
    key=home/'local.key'
    if create:
        with key.open('xb') as f:
            f.write(Fernet.generate_key())
        key.chmod(0o600)
    private(key)
    return Fernet(key.read_bytes())

def authorized_fields(home,account,fields):
    """由本机填表程序调用。账号摘要必须由 Dots 通过当前会话重新取得。"""
    home=Path(home)
    owner=access(home,account)
    path=home/'profile.enc'
    private(path)
    obj=json.loads(vault(home).decrypt(path.read_bytes()))
    require(obj['owner']==owner and obj['account']==account,"资料归属不匹配")
    data=obj["data"]
    validate(data, allow_empty=True)
    return {k:data[k] for k in fields if k in data}

def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['locate','init','status','update'],
                        help='locate 核对绑定，init 可只绑定账号，status 查字段名，update 至少填写一项')
    parser.add_argument('--stdin-json',action='store_true',help='仅从宿主安全输入流读取账号和所需字段')
    parser.add_argument('--extended',action='store_true',help='仅在需要时额外询问地址和身份证号码')
    opt=parser.parse_args()
    if opt.stdin_json:
        obj=json.load(sys.stdin)
        account=account_hash(obj['account'])
        data=obj.get('fields',{})
    else:
        if not sys.stdin.isatty():
            parser.error("请在本机终端隐藏输入，或用 --stdin-json 从宿主受保护的输入流读取。勿把资料发到制作工单。")
        account=account_hash(getpass.getpass('已登录服务名与账号，用英文冒号连接（隐藏输入） '))
        data={}
        if opt.action in ('init','update'):
            for k,label in FIELDS.items():
                if k in ('address','id_number') and not opt.extended: continue
                value=getpass.getpass(label+'（按需填写，可跳过） ').strip()
                if value:data[k]=value
    root=Path.home()/'.wenlv-private'
    home=root/account
    def out(**info):
        print(json.dumps(dict(home=str(home),account_sha256=account,**info),ensure_ascii=False))
    if opt.action=='locate':
        return out(bound=home.exists())
    if opt.action=='init':
        validate(data, allow_empty=True)
        import cryptography.fernet
        root.mkdir(mode=0o700,exist_ok=True)
        private(root,True)
        require(not home.exists(),"此账号已初始化，先核对现有身份，不可重复创建")
        home.mkdir(mode=0o700)
        atomic(home/'binding.json',json.dumps(dict(owner_id=str(uuid.uuid4()),account_sha256=account)).encode())
    private(root,True)
    owner=access(home,account)
    if opt.action!='init':
        current=authorized_fields(home,account,FIELDS)
        if opt.action=='status':
            return out(available=sorted(current))
        if data == {}:
            parser.error("update 至少填写一项报名资料。仅核对绑定或字段名时请用 locate 或 status。")
        validate(data)
        data={**current,**data}
        validate(data)
    obj=dict(owner=owner,account=account,data=data)
    atomic(home/'profile.enc',vault(home,opt.action=='init').encrypt(json.dumps(obj,ensure_ascii=False).encode()))
    require(authorized_fields(home,account,FIELDS)==data,"保存后复核失败")
    out(available=sorted(data))

if __name__=='__main__':
    os.umask(0o077)
    try:main()
    except ImportError:
        sys.exit("私有资料加密需要 cryptography，请在当前用户环境安装后继续")
    except Exception as e:
        sys.exit("个人资料未通过核验，未输出原文。请检查账号、目录权限、字段格式或已有绑定。"+type(e).__name__)
