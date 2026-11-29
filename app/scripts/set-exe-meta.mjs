// 给打好的 Vela.exe 换图标、写版本信息（文件属性里的「产品名称 / 文件说明」）。
// electron-packager 改 exe 资源要 wine；resedit 是纯 JS，在 Mac 上就能改。
//   node scripts/set-exe-meta.mjs <exe> <ico> <版本号>
import fs from 'node:fs';
import * as PELibrary from 'pe-library';
import * as ResEdit from 'resedit';

const [exePath, icoPath, version] = process.argv.slice(2);
const exe = PELibrary.NtExecutable.from(fs.readFileSync(exePath), { ignoreCert: true });
const res = PELibrary.NtExecutableResource.from(exe);
const lang = 2052; // 简体中文

const ico = ResEdit.Data.IconFile.from(fs.readFileSync(icoPath));
const groups = ResEdit.Resource.IconGroupEntry.fromEntries(res.entries);
const groupId = groups.length ? groups[0].id : 1;
const groupLang = groups.length ? groups[0].lang : 1033;
ResEdit.Resource.IconGroupEntry.replaceIconsForResource(res.entries, groupId, groupLang, ico.icons.map((i) => i.data));

const vi = ResEdit.Resource.VersionInfo.fromEntries(res.entries)[0] || ResEdit.Resource.VersionInfo.createEmpty();
const [a, b, c] = version.split('.').map(Number);
vi.setFileVersion(a, b, c, 0, 1033);
vi.setProductVersion(a, b, c, 0, 1033);
for (const l of [{ lang: 1033, codepage: 1200 }, { lang, codepage: 1200 }]) {
  vi.setStringValues(l, {
    ProductName: '轻舟',
    FileDescription: '轻舟 桌面助手',
    CompanyName: 'Vela Contributors',
    LegalCopyright: 'Vela Contributors',
    OriginalFilename: 'Vela.exe',
    InternalName: 'Vela',
    FileVersion: version,
    ProductVersion: version,
  });
}
vi.outputToResourceEntries(res.entries);
res.outputResource(exe);
fs.writeFileSync(exePath, Buffer.from(exe.generate()));
console.log(`已写入图标和版本信息：${exePath}`);
