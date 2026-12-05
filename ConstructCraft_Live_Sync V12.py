bl_info = {
    "name": "ConstructCraft Live Sync",
    "author": "Hermes Gabriel",
    "version": (1, 2, 0),
    "blender": (5, 2, 0),
    "location": "View3D > Sidebar (N) > ConstructCraft",
    "description": "BIM synchronization between ConstructCraft (.ccad) and Blender on macOS & Windows",
    "category": "Import-Export",
}

import bpy
import os
import sys
import json
import subprocess
import tempfile
import shutil
from bpy.props import StringProperty, BoolProperty, FloatProperty, IntProperty
from bpy.types import Operator, Panel, PropertyGroup, AddonPreferences


# ==============================================================================
# UTILIDADES Y AUTODETECCIÓN MULTIPLATAFORMA (macOS / Windows / Linux)
# ==============================================================================

def detect_default_ccad_path():
    if sys.platform == "darwin":
        candidates = [
            "/Applications/ConstructCraft.app/Contents/MacOS/ccad",
            os.path.expanduser("~/Applications/ConstructCraft.app/Contents/MacOS/ccad"),
            "/opt/homebrew/bin/ccad",
            "/usr/local/bin/ccad",
        ]
    elif os.name == "nt":
        candidates = [
            r"D:\Program Files\ConstructCraft\ccad.exe",
            r"C:\Program Files\ConstructCraft\ccad.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\ConstructCraft\ccad.exe"),
        ]
    else:
        candidates = [
            "/usr/local/bin/ccad",
            "/usr/bin/ccad",
            os.path.expanduser("~/.local/bin/ccad"),
        ]

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    which_ccad = shutil.which("ccad")
    if which_ccad:
        return which_ccad

    return "/Applications/ConstructCraft.app/Contents/MacOS/ccad" if sys.platform == "darwin" else r"D:\Program Files\ConstructCraft\ccad.exe"


def get_addon_prefs(context):
    addon = context.preferences.addons.get(__name__)
    return addon.preferences if addon else None


def resolve_ccad_executable(context):
    prefs = get_addon_prefs(context)
    if prefs and prefs.ccad_executable:
        path = os.path.expanduser(bpy.path.abspath(prefs.ccad_executable))
        if os.path.isfile(path):
            return path
    return detect_default_ccad_path()


def get_or_create_collection(name, parent=None):
    col = bpy.data.collections.get(name)
    if col is None:
        col = bpy.data.collections.new(name)
        target_parent = parent if parent else bpy.context.scene.collection
        target_parent.children.link(col)
    return col


def build_ccad_key(obj):
    if "ccad_sync_key" in obj:
        return str(obj["ccad_sync_key"])
    uid = obj.get("unique_id") or obj.get("uniqueId")
    eid = obj.get("id")
    if uid:
        return f"uid:{uid}"
    if eid is not None:
        return f"id:{eid}"
    base_name = obj.name.split(".")[0]
    return f"name:{base_name}"


def copy_bim_custom_props(src_obj, dst_obj):
    for k in list(dst_obj.keys()):
        if k not in ("_RNA_UI", "ccad_sync_key"):
            del dst_obj[k]
    for k, v in src_obj.items():
        if k != "_RNA_UI":
            dst_obj[k] = v


def is_viewport_rendering(context):
    screen = getattr(context, "screen", None)
    if not screen:
        return False
    for area in screen.areas:
        if area.type == "VIEW_3D":
            for space in area.spaces:
                if space.type == "VIEW_3D" and space.shading.type == "RENDERED":
                    return True
    return False


# ==============================================================================
# MOTOR DE SINCRONIZACIÓN INCREMENTAL
# ==============================================================================

def run_ccad_gltf_export(ccad_exe, ccad_file, glb_out_path, view_name="", use_draco=False):
    if not ccad_file.lower().endswith(".ccad"):
        raise ValueError(f"El archivo debe tener extensión .ccad (recibido: {os.path.basename(ccad_file)})")

    if sys.platform != "win32" and not os.access(ccad_exe, os.X_OK):
        try:
            os.chmod(ccad_exe, 0o755)
        except Exception:
            pass

    args_dict = {
        "path": glb_out_path.replace("\\", "/"),
        "draco": bool(use_draco),
    }
    if view_name and view_name.strip():
        args_dict["view"] = view_name.strip()

    args_json_path = os.path.join(tempfile.gettempdir(), "ccad_gltf_args.json")
    with open(args_json_path, "w", encoding="utf-8") as f:
        json.dump(args_dict, f, ensure_ascii=False)

    cmd = [
        ccad_exe,
        "-p",
        ccad_file.replace("\\", "/"),
        "run",
        "gltf_export",
        f"@{args_json_path.replace(chr(92), '/')}",
    ]

    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

    env = os.environ.copy()
    env["LC_ALL"] = "en_US.UTF-8"
    env["LANG"] = "en_US.UTF-8"

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        startupinfo=startupinfo,
        env=env,
        timeout=60,
    )

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "Unknown ccad error").strip()
        raise RuntimeError(f"ccad error ({proc.returncode}): {err_msg}")

    if not os.path.isfile(glb_out_path):
        raise RuntimeError(f"ccad did not produce GLB output: {proc.stdout.strip()}")

    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return {"raw_stdout": proc.stdout.strip()}


def sync_glb_into_scene(context, glb_path, preserve_materials=True, root_col_name="ConstructCraft_BIM"):
    root_col = get_or_create_collection(root_col_name)

    existing_by_key = {}
    for obj in list(root_col.all_objects):
        key = build_ccad_key(obj)
        existing_by_key[key] = obj

    before_objs = set(bpy.data.objects)
    before_mats = {m.name: m for m in bpy.data.materials}

    bpy.ops.import_scene.gltf(filepath=glb_path)

    imported_objs = [o for o in bpy.data.objects if o not in before_objs]
    imported_mats = [m for m in bpy.data.materials if m.name not in before_mats]

    mat_remap = {}
    if preserve_materials:
        for new_mat in imported_mats:
            base_mat_name = new_mat.name.rsplit(".", 1)[0] if "." in new_mat.name else new_mat.name
            if base_mat_name in before_mats:
                mat_remap[new_mat] = before_mats[base_mat_name]
            elif new_mat.name in before_mats:
                mat_remap[new_mat] = before_mats[new_mat.name]

    seen_keys = set()
    created_count = 0
    updated_count = 0

    for imp_obj in imported_objs:
        if imp_obj.type != "MESH" and "id" not in imp_obj and "unique_id" not in imp_obj:
            continue

        target_col = root_col
        if imp_obj.parent and imp_obj.parent.type == "EMPTY":
            lvl_name = imp_obj.parent.name.split(".")[0].strip()
            if lvl_name and lvl_name.lower() not in ("root", "scene"):
                target_col = get_or_create_collection(f"CC_{lvl_name}", parent=root_col)

        if imp_obj.type == "MESH" and imp_obj.data and preserve_materials:
            mesh_data = imp_obj.data
            for idx, mat in enumerate(mesh_data.materials):
                if mat in mat_remap:
                    mesh_data.materials[idx] = mat_remap[mat]

        sync_key = build_ccad_key(imp_obj)
        seen_keys.add(sync_key)
        world_mat = imp_obj.matrix_world.copy()

        if sync_key in existing_by_key:
            dst_obj = existing_by_key[sync_key]
            dst_obj.matrix_world = world_mat
            copy_bim_custom_props(imp_obj, dst_obj)

            if imp_obj.type == "MESH" and dst_obj.type == "MESH" and imp_obj.data:
                old_mesh = dst_obj.data
                new_mesh = imp_obj.data
                if preserve_materials and len(old_mesh.materials) > 0:
                    old_mats_by_name = {m.name: m for m in old_mesh.materials if m}
                    for i, m in enumerate(new_mesh.materials):
                        if m and m.name in old_mats_by_name:
                            new_mesh.materials[i] = old_mats_by_name[m.name]
                dst_obj.data = new_mesh
                imp_obj.data = None
                if old_mesh and old_mesh.users == 0:
                    bpy.data.meshes.remove(old_mesh)

            if dst_obj.name not in target_col.objects:
                for c in list(dst_obj.users_collection):
                    c.objects.unlink(dst_obj)
                target_col.objects.link(dst_obj)

            updated_count += 1
        else:
            imp_obj.parent = None
            imp_obj.matrix_world = world_mat
            imp_obj["ccad_sync_key"] = sync_key

            clean_name = imp_obj.name.split(".")[0]
            if clean_name not in bpy.data.objects:
                imp_obj.name = clean_name

            for c in list(imp_obj.users_collection):
                c.objects.unlink(imp_obj)
            target_col.objects.link(imp_obj)
            created_count += 1

    for imp_obj in imported_objs:
        if imp_obj.name in bpy.data.objects and "ccad_sync_key" not in imp_obj:
            mesh_to_clean = imp_obj.data if imp_obj.type == "MESH" else None
            bpy.data.objects.remove(imp_obj, do_unlink=True)
            if mesh_to_clean and mesh_to_clean.users == 0:
                bpy.data.meshes.remove(mesh_to_clean)

    for dup_mat in mat_remap.keys():
        if dup_mat.name in bpy.data.materials and dup_mat.users == 0:
            bpy.data.materials.remove(dup_mat)

    deleted_count = 0
    for key, old_obj in existing_by_key.items():
        if key not in seen_keys and old_obj.name in bpy.data.objects:
            mesh_to_clean = old_obj.data if old_obj.type == "MESH" else None
            bpy.data.objects.remove(old_obj, do_unlink=True)
            if mesh_to_clean and mesh_to_clean.users == 0:
                bpy.data.meshes.remove(mesh_to_clean)
            deleted_count += 1

    return created_count, updated_count, deleted_count


def perform_full_sync(context):
    props = context.scene.ccad_sync
    ccad_exe = resolve_ccad_executable(context)
    ccad_file = os.path.expanduser(bpy.path.abspath(props.project_filepath))

    if not ccad_exe or not os.path.isfile(ccad_exe):
        raise FileNotFoundError(f"ccad binary not found: {ccad_exe}")
    if not ccad_file or not os.path.isfile(ccad_file):
        raise FileNotFoundError(f"Project file not found: {ccad_file}")

    stat_info = os.stat(ccad_file)
    tmp_dir = tempfile.gettempdir()
    base_name = os.path.splitext(os.path.basename(ccad_file))[0]
    glb_temp = os.path.join(tmp_dir, f"ccad_live_{base_name}.glb")

    meta = run_ccad_gltf_export(
        ccad_exe=ccad_exe,
        ccad_file=ccad_file,
        glb_out_path=glb_temp,
        view_name=props.target_view_name,
        use_draco=props.use_draco,
    )

    created, updated, deleted = sync_glb_into_scene(
        context=context,
        glb_path=glb_temp,
        preserve_materials=props.preserve_materials,
    )

    props.last_mtime_ns = str(stat_info.st_mtime_ns)
    props.last_size = stat_info.st_size
    tris = meta.get("triangles", "?")
    props.status_text = f"+{created} / ~{updated} / -{deleted} | Tris: {tris}"
    return created, updated, deleted


# ==============================================================================
# TIMER OPCIONAL
# ==============================================================================

def ccad_live_diff_timer():
    scene = getattr(bpy.context, "scene", None)
    if scene is None or not hasattr(scene, "ccad_sync"):
        return None

    props = scene.ccad_sync
    if not props.is_connected or not props.auto_sync:
        return None

    if props.pause_while_rendered and is_viewport_rendering(bpy.context):
        return max(1.0, props.poll_interval)

    ccad_file = os.path.expanduser(bpy.path.abspath(props.project_filepath))
    if ccad_file and os.path.isfile(ccad_file):
        try:
            stat_info = os.stat(ccad_file)
            cur_mtime_ns = str(stat_info.st_mtime_ns)
            cur_size = stat_info.st_size
            if cur_mtime_ns != props.last_mtime_ns or cur_size != props.last_size:
                perform_full_sync(bpy.context)
        except Exception as exc:
            props.status_text = f"Error: {str(exc)[:64]}"

    return max(1.0, props.poll_interval)


# ==============================================================================
# PREFERENCIAS DEL ADD-ON Y PROPIEDADES DE ESCENA
# ==============================================================================

class CCADSyncPreferences(AddonPreferences):
    bl_idname = __name__

    ccad_executable: StringProperty(
        name="ccad Executable Path",
        description="Full path to ccad binary (/Applications/ConstructCraft.app/Contents/MacOS/ccad on macOS)",
        subtype="FILE_PATH",
        default=detect_default_ccad_path(),
    )

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        box.label(text="ConstructCraft CLI Configuration", icon="PREFERENCES")
        box.prop(self, "ccad_executable")
        exe_path = os.path.expanduser(bpy.path.abspath(self.ccad_executable))
        if os.path.isfile(exe_path):
            box.label(text="Status: ccad verified", icon="CHECKMARK")
        else:
            box.label(text="Status: Executable not found at path", icon="ERROR")


class CCADSyncProperties(PropertyGroup):
    project_filepath: StringProperty(
        name="Project (.ccad)",
        description="ConstructCraft .ccad project file to synchronize",
        subtype="FILE_PATH",
        default="",
    )
    target_view_name: StringProperty(
        name="3D View (Optional)",
        description="3D view name or ID in ConstructCraft (empty = default 3D view)",
        default="",
    )
    is_connected: BoolProperty(
        name="Connected",
        default=False,
    )
    auto_sync: BoolProperty(
        name="Live Diff (Auto-Sync)",
        description="Optional background file watcher (disabled by default to protect viewport rendering)",
        default=False,
    )
    pause_while_rendered: BoolProperty(
        name="Pausar en Modo Render",
        description="Do not trigger background updates while a 3D viewport is in Rendered shading",
        default=True,
    )
    preserve_materials: BoolProperty(
        name="Conservar Materiales Blender",
        description="Keep custom materials assigned or edited in Blender across updates",
        default=True,
    )
    use_draco: BoolProperty(
        name="Compresión Draco",
        description="Use Draco compression during glTF transfer",
        default=False,
    )
    poll_interval: FloatProperty(
        name="Intervalo (s)",
        default=2.0,
        min=1.0,
        max=15.0,
    )
    last_mtime_ns: StringProperty(
        name="Last Modified Time (ns)",
        default="0",
    )
    last_size: IntProperty(
        name="Last File Size",
        default=0,
    )
    status_text: StringProperty(
        name="Status",
        default="Desconectado",
    )


# ==============================================================================
# OPERADORES
# ==============================================================================

class CCAD_OT_Connect(Operator):
    bl_idname = "ccad_sync.connect"
    bl_label = "Conectar"
    bl_description = "Connect to the .ccad project and perform initial synchronization"

    def execute(self, context):
        props = context.scene.ccad_sync
        try:
            perform_full_sync(context)
            props.is_connected = True
            if props.auto_sync and not bpy.app.timers.is_registered(ccad_live_diff_timer):
                bpy.app.timers.register(ccad_live_diff_timer, first_interval=props.poll_interval)
            self.report({"INFO"}, f"ConstructCraft conectado: {props.status_text}")
            return {"FINISHED"}
        except Exception as exc:
            props.is_connected = False
            props.status_text = f"Error: {exc}"
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class CCAD_OT_SyncNow(Operator):
    bl_idname = "ccad_sync.sync_now"
    bl_label = "Sincronizar Ahora"
    bl_description = "Synchronize changes from the .ccad project into Blender"

    def execute(self, context):
        props = context.scene.ccad_sync
        try:
            perform_full_sync(context)
            self.report({"INFO"}, f"Sincronizado: {props.status_text}")
            return {"FINISHED"}
        except Exception as exc:
            props.status_text = f"Error: {exc}"
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class CCAD_OT_Disconnect(Operator):
    bl_idname = "ccad_sync.disconnect"
    bl_label = "Desconectar"
    bl_description = "Disconnect project and stop any active watcher"

    def execute(self, context):
        props = context.scene.ccad_sync
        props.is_connected = False
        props.auto_sync = False
        if bpy.app.timers.is_registered(ccad_live_diff_timer):
            bpy.app.timers.unregister(ccad_live_diff_timer)
        props.status_text = "Desconectado"
        self.report({"INFO"}, "ConstructCraft Live Sync desconectado")
        return {"FINISHED"}


class CCAD_OT_ToggleAutoSync(Operator):
    bl_idname = "ccad_sync.toggle_auto_sync"
    bl_label = "Live Diff (Auto-Sync)"
    bl_description = "Toggle optional background file watching on .ccad save"

    def execute(self, context):
        props = context.scene.ccad_sync
        props.auto_sync = not props.auto_sync
        if props.is_connected and props.auto_sync:
            if not bpy.app.timers.is_registered(ccad_live_diff_timer):
                bpy.app.timers.register(ccad_live_diff_timer, first_interval=props.poll_interval)
        else:
            if bpy.app.timers.is_registered(ccad_live_diff_timer):
                bpy.app.timers.unregister(ccad_live_diff_timer)
        return {"FINISHED"}


class CCAD_OT_OpenPrefs(Operator):
    bl_idname = "ccad_sync.open_prefs"
    bl_label = "Configurar ccad"
    bl_description = "Open ConstructCraft Live Sync Add-on Preferences"

    def execute(self, context):
        bpy.ops.screen.userpref_show("INVOKE_DEFAULT")
        context.preferences.active_section = "ADDONS"
        bpy.ops.preferences.addon_expand(module=__name__)
        return {"FINISHED"}


# ==============================================================================
# PANEL UI EN VIEW3D (SIDEBAR N)
# ==============================================================================

class CCAD_PT_LiveSyncPanel(Panel):
    bl_label = "ConstructCraft Live Sync"
    bl_idname = "CCAD_PT_live_sync"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "ConstructCraft"

    def draw(self, context):
        layout = self.layout
        props = context.scene.ccad_sync
        ccad_exe = resolve_ccad_executable(context)

        exe_box = layout.box()
        row = exe_box.row(align=True)
        if os.path.isfile(ccad_exe):
            row.label(text="CLI: ccad listo", icon="CHECKMARK")
        else:
            row.label(text="CLI: ccad no encontrado", icon="ERROR")
        row.operator("ccad_sync.open_prefs", text="", icon="PREFERENCES")

        proj_box = layout.box()
        proj_box.label(text="Proyecto BIM (.ccad)", icon="FILE_3D")
        proj_box.prop(props, "project_filepath", text="")
        proj_box.prop(props, "target_view_name")

        ctrl_box = layout.box()
        if not props.is_connected:
            col = ctrl_box.column(align=True)
            col.scale_y = 1.3
            col.operator("ccad_sync.connect", icon="LINKED")
        else:
            col = ctrl_box.column(align=True)
            col.scale_y = 1.3
            col.operator("ccad_sync.sync_now", icon="FILE_REFRESH")

            row_sub = ctrl_box.row(align=True)
            icon_auto = "PAUSE" if props.auto_sync else "PLAY"
            row_sub.operator(
                "ccad_sync.toggle_auto_sync",
                text="Auto-Sync: ON" if props.auto_sync else "Auto-Sync: OFF",
                icon=icon_auto,
                depress=props.auto_sync,
            )
            row_sub.operator("ccad_sync.disconnect", icon="UNLINKED")

        opt_box = layout.box()
        opt_box.prop(props, "preserve_materials")
        opt_box.prop(props, "use_draco")
        if props.auto_sync:
            opt_box.prop(props, "pause_while_rendered")
            opt_box.prop(props, "poll_interval")

        status_box = layout.box()
        status_icon = "RADIOBUT_ON" if props.is_connected else "RADIOBUT_OFF"
        status_box.label(text=props.status_text, icon=status_icon)


# ==============================================================================
# REGISTRO
# ==============================================================================

classes = (
    CCADSyncPreferences,
    CCADSyncProperties,
    CCAD_OT_Connect,
    CCAD_OT_SyncNow,
    CCAD_OT_Disconnect,
    CCAD_OT_ToggleAutoSync,
    CCAD_OT_OpenPrefs,
    CCAD_PT_LiveSyncPanel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.ccad_sync = bpy.props.PointerProperty(type=CCADSyncProperties)


def unregister():
    if bpy.app.timers.is_registered(ccad_live_diff_timer):
        bpy.app.timers.unregister(ccad_live_diff_timer)
    if hasattr(bpy.types.Scene, "ccad_sync"):
        del bpy.types.Scene.ccad_sync
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()