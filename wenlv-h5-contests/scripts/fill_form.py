#!/usr/bin/env python3
"""仅在原 DOCX 的指定空单元格填写本次允许的字段，不处理签署。"""
import argparse, os, re, sys, json, tempfile
from pathlib import Path
from docx import Document
from profile import authorized_fields, FIELDS
from ledger import require, private

def cell(doc,path):
    table,row,column=(int(x)-1 for x in path.split('.'))
    require(min(table,row,column)>=0,"表、行、列从 1 开始")
    return doc.tables[table].cell(row,column)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home',required=True,type=Path)
    parser.add_argument('--account-sha256',required=True)
    parser.add_argument('--source',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--field',action='append',required=True,help='字段名=表序号.行号.列号，均从 1 开始')
    a=parser.parse_args()
    require(a.source.is_file() and a.source.suffix.lower()=='.docx' and not a.source.is_symlink(),'需要 DOCX 原表')
    dest=a.output
    require(not dest.exists() and not dest.is_symlink() and dest.suffix.lower()=='.docx' and
            a.home.resolve() in dest.resolve().parents,'输出须为该用户私有目录中的新 DOCX')
    private(dest.parent,True)
    keys={}
    for item in a.field:
        k,path=item.split('=',1)
        require(k in FIELDS and k not in keys and re.fullmatch(r'[1-9]\d*\.[1-9]\d*\.[1-9]\d*',path),'不支持的字段或单元格')
        keys[k]=path
    data=authorized_fields(a.home,a.account_sha256,keys)
    require(set(data)==set(keys),'缺少报名资料')
    doc=Document(a.source)
    written=set()
    for k,pos in keys.items():
        target=cell(doc,pos)
        require(target._tc not in written and not target.text.strip() and
                not target._tc.xpath('.//w:drawing|.//w:object|.//w:fldChar|.//w:sdt|.//w:tbl|.//w:pict'),
                '合并单元格重复、非空或含特殊内容')
        written.add(target._tc)
        target.paragraphs[0].add_run(data[k])
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        path=Path(folder)/'form.docx'
        doc.save(path)
        check=Document(path)
        require(all(cell(check,pos).text.strip()==data[k] for k,pos in keys.items()),'资料回读不一致')
        os.link(path,dest)
    print(json.dumps(dict(filled=sorted(keys)),ensure_ascii=False))

if __name__=='__main__':
    os.umask(0o077)
    try:main()
    except Exception as e:
        sys.exit('未完成表格写入，请检查当前绑定、原表坐标、字段和输出目录。'+type(e).__name__)
