import bpy

from mathutils import Matrix
from os import path

from .types.anm import Anm, AnmAnimation
from .types.ska import Ska
from .types.tmo import Tmo

POSEDATA_PREFIX = 'pose.bones["%s"].'
_IDENTITY = Matrix.Identity(4)
_LINEAR_INTERPOLATION = None


def _linear_interpolation():
    global _LINEAR_INTERPOLATION
    if _LINEAR_INTERPOLATION is None:
        _LINEAR_INTERPOLATION = bpy.types.Keyframe.bl_rna.properties["interpolation"].enum_items["LINEAR"].value
    return _LINEAR_INTERPOLATION


def _write_samples(curve, samples):
    count = len(samples)
    if not count:
        return

    points = curve.keyframe_points
    points.add(count)
    coordinates = [0.0] * (count * 2)
    for index, (frame, value) in enumerate(samples):
        coordinates[index * 2] = frame
        coordinates[index * 2 + 1] = value
    points.foreach_set("co", coordinates)
    points.foreach_set("interpolation", [_linear_interpolation()] * count)
    curve.update()


def _bind_action_curves(action):
    if bpy.app.version < (4, 4, 0):
        return action.fcurves, action.groups, None

    slot = action.slots.new('OBJECT', 'ANM')
    layer = action.layers.new("Layer")
    strip = layer.strips.new(type='KEYFRAME')
    channelbag = strip.channelbag(slot, ensure=True)
    return channelbag.fcurves, channelbag.groups, slot


def _new_fcurve(fcurves, data_path, index, group):
    if bpy.app.version >= (5, 0, 0):
        return fcurves.new(data_path, index=index, group_name=group.name)
    if bpy.app.version < (4, 4, 0):
        return fcurves.new(data_path, index=index, action_group=group.name)

    curve = fcurves.new(data_path, index=index)
    curve.group = group
    return curve


def _bone_basis(bone):
    rest = bone.matrix_local
    if bone.parent:
        parent = bone.parent.matrix_local
        local_rot = (parent.inverted_safe() @ rest).to_quaternion()
    else:
        parent = _IDENTITY
        local_rot = rest.to_quaternion()
    return rest.inverted() @ parent, local_rot


def _set_object_mode(context, arm_obj, mode):
    if arm_obj.mode == mode:
        return
    try:
        if bpy.app.version >= (3, 2, 0):
            with context.temp_override(object=arm_obj, active_object=arm_obj):
                bpy.ops.object.mode_set(mode=mode)
        else:
            bpy.ops.object.mode_set(mode=mode)
    except RuntimeError:
        pass


def create_action(act_name, arm_obj, rw_animation: AnmAnimation, options, reporter):
    fps = options["fps"]
    location_scale = options["location_scale"]
    bones = arm_obj.data.bones

    act = bpy.data.actions.new(act_name)
    action_fcurves, action_groups, slot = _bind_action_curves(act)

    bases = []
    prev_rots = [None] * len(bones)
    bones_map = {}
    for bone_id, bone in enumerate(bones):
        pose_bone = arm_obj.pose.bones[bone.name]
        pose_bone.rotation_mode = 'QUATERNION'
        pose_bone.location = (0, 0, 0)
        pose_bone.rotation_quaternion = (1, 0, 0, 0)
        bases.append(_bone_basis(bone))

        bone_tag = bone.get("bone_id")
        if bone_tag is not None:
            bones_map[bone_tag] = bone_id

    location_samples = {}
    rotation_samples = {}
    missing_bones = set()
    need_bones_num = 0

    for kf in rw_animation.keyframes:
        if kf.is_indexed_bones():
            bone_id = kf.bone_id
            if bone_id >= len(bones):
                need_bones_num = max(need_bones_num, bone_id + 1 - len(bones))
                continue
        else:
            bone_id = bones_map.get(kf.bone_id)
            if bone_id is None:
                missing_bones.add(kf.bone_id)
                continue

        frame = kf.time * fps
        if kf.is_pose_space():
            pos = None if kf.pos is None else kf.pos * location_scale
            rot = kf.rot
        else:
            to_basis, local_rot = bases[bone_id]
            pos = None if kf.pos is None else (to_basis @ Matrix.Translation(kf.pos)).to_translation()
            rot = None if kf.rot is None else local_rot.rotation_difference(kf.rot)

        if pos is not None:
            location_samples.setdefault(bone_id, []).append((frame, pos.x, pos.y, pos.z))

        if rot is not None:
            prev_rot = prev_rots[bone_id]
            if prev_rot is not None:
                alt_rot = rot.copy()
                alt_rot.negate()
                if rot.rotation_difference(prev_rot).angle > alt_rot.rotation_difference(prev_rot).angle:
                    rot = alt_rot
            prev_rots[bone_id] = rot
            rotation_samples.setdefault(bone_id, []).append((frame, rot.w, rot.x, rot.y, rot.z))

    animated_bone_ids = set(location_samples) | set(rotation_samples)
    for bone_id, bone in enumerate(bones):
        if bone_id not in animated_bone_ids:
            continue
        group = action_groups.new(name=bone.name)
        data_prefix = POSEDATA_PREFIX % bone.name

        locations = location_samples.get(bone_id)
        if locations:
            for index in range(3):
                curve = _new_fcurve(action_fcurves, data_prefix + "location", index, group)
                _write_samples(curve, [(frame, values[index]) for frame, *values in locations])

        rotations = rotation_samples.get(bone_id)
        if rotations:
            for index in range(4):
                curve = _new_fcurve(action_fcurves, data_prefix + "rotation_quaternion", index, group)
                _write_samples(curve, [(frame, values[index]) for frame, *values in rotations])

    if need_bones_num:
        reporter.warning("The armature is missing %d bones for action" % need_bones_num, act.name)

    if missing_bones:
        reporter.warning("No bones were found with ID:", ", ".join(str(idx) for idx in missing_bones), "for action", act.name)

    if slot is not None:
        act.slots.active = slot

    return act, slot


def load(context, filepath, options, reporter):
    arm_obj = context.view_layer.objects.active
    if arm_obj is None or arm_obj.type != 'ARMATURE' or arm_obj.data is None:
        return

    rw_animations = []
    rw_version = None

    ext = path.splitext(filepath)[-1].lower()
    if ext == ".ska":
        ska = Ska.load(filepath)
        rw_animations = [ska.animation]
        rw_version = None

    elif ext == ".tmo":
        tmo = Tmo.load(filepath)
        if tmo.chunks:
            rw_animations = [chunk.animation for chunk in tmo.chunks]
            rw_version = tmo.chunks[0].version

    else:
        anm = Anm.load(filepath)
        if anm.chunks:
            chunk_idx, chunks_num = 0, len(anm.chunks)
            while chunk_idx < chunks_num:
                next_chunk_idx = chunk_idx + 1
                rw_anim = anm.chunks[chunk_idx].animation

                if next_chunk_idx < chunks_num:
                    next_rw_anim = anm.chunks[next_chunk_idx].animation

                    if rw_anim.is_mergable_with(next_rw_anim):
                        rw_anim.merge_with(next_rw_anim)
                        next_chunk_idx += 1

                rw_animations.append(rw_anim)
                chunk_idx = next_chunk_idx

            rw_version = anm.chunks[0].version

    if not rw_animations:
        return

    animation_data = arm_obj.animation_data
    if not animation_data:
        animation_data = arm_obj.animation_data_create()

    _set_object_mode(context, arm_obj, 'POSE')

    context.scene.frame_start = 0
    for anim in rw_animations:
        act, slot = create_action(path.basename(filepath), arm_obj, anim, options, reporter)
        animation_data.action = act
        if slot is not None:
            animation_data.action_slot = slot
        context.scene.frame_end = int(anim.duration * options["fps"])

        if rw_version is not None:
            act['dragonff_rw_version'] = rw_version

    _set_object_mode(context, arm_obj, 'OBJECT')

    reporter.imported_actions_num += len(rw_animations)
