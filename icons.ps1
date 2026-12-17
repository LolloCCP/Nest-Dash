# Saves the 128 px icon of every file in folder $args[0] as a PNG in $args[1], and the program it starts as a .txt. Windows shows shortcut icons only through this shell interface.
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @'
using System; using System.Drawing; using System.Drawing.Imaging; using System.Runtime.InteropServices;
[ComImport, Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IShellItemImageFactory { void GetImage(long size, int flags, out IntPtr bitmap); }
public static class ShellIcon {
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  static extern void SHCreateItemFromParsingName(string path, IntPtr bind, [MarshalAs(UnmanagedType.LPStruct)] Guid iid, [MarshalAs(UnmanagedType.Interface)] out IShellItemImageFactory item);
  public static void Save(string path, string png) {
    IShellItemImageFactory f; IntPtr h;
    SHCreateItemFromParsingName(path, IntPtr.Zero, typeof(IShellItemImageFactory).GUID, out f);
    f.GetImage(128L | (128L << 32), 4, out h);
    using (var b = Image.FromHbitmap(h)) {
      var d = b.LockBits(new Rectangle(0, 0, b.Width, b.Height), ImageLockMode.ReadOnly, b.PixelFormat);
      using (var a = new Bitmap(b.Width, b.Height, d.Stride, PixelFormat.Format32bppPArgb, d.Scan0)) a.Save(png, ImageFormat.Png);
      b.UnlockBits(d);
    }
  }
}
'@
$out = $args[1]
(New-Object -ComObject Shell.Application).Namespace($args[0]).Items() | % {
  $target = $_.ExtendedProperty('System.Link.TargetParsingPath')
  if ($_.ExtendedProperty('System.AppUserModel.ID') -eq 'Microsoft.Windows.Explorer') { $target = 'explorer.exe' }
  if ($_.Path -like '*.exe') { $target = $_.Path }
  if ($target -like '*.exe') { [IO.File]::WriteAllText("$out\$([IO.Path]::GetFileNameWithoutExtension($_.Path)).txt", [IO.Path]::GetFileNameWithoutExtension($target)) }
}
Get-ChildItem $args[0] | % { try { [ShellIcon]::Save($_.FullName, "$out\$($_.BaseName).png") } catch { "$($_.TargetObject) $_" } }
