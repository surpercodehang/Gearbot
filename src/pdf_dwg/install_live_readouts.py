"""Install the local AutoCAD companion using its application bundle mechanism."""
import os
from pathlib import Path
import re
import sys
import tempfile
import xml.etree.ElementTree as xml

sys.path.insert(0,str(Path(__file__).resolve().parent))
from engine.cad_tools import CAD_SERIES, ensure_engine_dll


def write_if_changed(path,data):
    if path.is_file() and path.read_bytes()==data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as output:
        temporary=Path(output.name)
        output.write(data)
    try:
        os.replace(temporary,path)
    finally:
        temporary.unlink(missing_ok=True)


def install():
    if not CAD_SERIES or not re.fullmatch(r'R\d+\.\d+',CAD_SERIES):
        raise RuntimeError('未找到可注册 GearBot 尺寸联动组件的 AutoCAD 版本。')
    engine=ensure_engine_dll(desktop=True)
    root=Path(os.environ['ProgramData'])/'Autodesk/ApplicationPlugins/GearBotDimensionLive.bundle'
    relative=Path('Contents')/engine.parent.name/engine.name
    module=root/relative
    module.parent.mkdir(parents=True,exist_ok=True)
    write_if_changed(module,engine.read_bytes())
    application=xml.Element('ApplicationPackage',SchemaVersion='1.0',AppVersion='1.0.0',
                            Name='GearBot Dimension Live',ProductCode='{AEC80955-204F-4413-9ACE-B049802C7724}')
    xml.SubElement(application,'CompanyDetails',Name='GearBot')
    xml.SubElement(application,'RuntimeRequirements',OS='Win64',Platform='AutoCAD',
                   SeriesMin=CAD_SERIES,SeriesMax=CAD_SERIES)
    components=xml.SubElement(application,'Components')
    entry=xml.SubElement(components,'ComponentEntry',AppName='GearBotDimensionLive',
                         ModuleName='./'+relative.as_posix(),LoadOnAutoCADStartup='True',LoadOnAppearance='True',
                         LoadOnCommandInvocation='True')
    commands=xml.SubElement(entry,'Commands',GroupName='GearBotReadouts')
    xml.SubElement(commands,'Command',Global='GBREADOUTSTATUS',Local='GBREADOUTSTATUS')
    write_if_changed(root/'PackageContents.xml',xml.tostring(application,encoding='utf-8',xml_declaration=True))
    return module


if __name__=='__main__':
    print(install())
