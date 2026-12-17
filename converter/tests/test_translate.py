"""Tests for gameport.translate: inline samplers (samplers fixed in the shader, not tied to a texture) and
StructuredBuffers, from the shared parameters and from the per-variant record (resource kinds 4 and 2).

    cd converter && python3 -m unittest tests.test_translate

The record, reflection and Metal-record tests need nothing. The Lantern Run test translates Unity's 2D-physics debug
shaders (a StructuredBuffer each) from the Windows build and compares with Unity's own Mac build of them.
The naming tests need nothing. The HLSLcc test translates UI Toolkit's runtime shader (Hidden/Internal-UIRDefault)
from the video test game built with Unity 2020.3 (samples/video-test/input/) and is skipped
when that build or HLSLcc isn't here.
"""
import os
import re
import struct
import unittest
from pathlib import Path

from gameport import translate
from gameport.metal import canonical_params, metal_param_record
from gameport.rdef import SIT_STRUCTURED, build_rdef
from gameport.translate import ParamError, build_spec, inline_sampler_name, parse_params, structured_strides

REPO = Path(__file__).resolve().parents[2]
UNITY_2020 = Path("/Applications/Unity/Hub/Editor/2020.3.25f1/Unity.app/Contents")
BUILTIN_2020 = REPO / "samples/video-test/input/2020.3.25f1/VideoTest/VideoTest_Data/Resources/unity_builtin_extra"
UNITY_6000_3 = Path("/Applications/Unity/Hub/Editor/6000.3.24f1/Unity.app/Contents")
LANTERN = REPO / "samples/lantern-run/builds"
LANTERN_WIN = LANTERN / "windows/LanternRun_Data/Resources/unity_builtin_extra"
LANTERN_MAC = LANTERN / "mac/Lantern Run.app/Contents/Resources/Data/Resources/unity_builtin_extra"


def pstr(s):
    b = s.encode()
    return struct.pack("<I", len(b)) + b + b"\0" * ((-len(b)) % 4)


def record(resources):
    """A 6000.x per-variant parameter record: only the unnamed cbuffer, then the given resources."""
    out = struct.pack("<II", 0, 1) + pstr("") + struct.pack("<III", 0, 0, 0) + struct.pack("<I", len(resources))
    for name, kind, *vals in resources:
        out += pstr(name) + struct.pack("<I", kind) + struct.pack("<%dI" % len(vals), *vals)
    return out


class InlineSamplerNames(unittest.TestCase):
    def test_names_carry_filter_and_wrap(self):
        # Unity 2020.3's UI shader: 84 = point + clamp on U, V and W; 85 = the same with linear filtering
        self.assertEqual(inline_sampler_name(84, 0), "gp_point_clamp_s0")
        self.assertEqual(inline_sampler_name(85, 1), "gp_linear_clamp_s1")
        self.assertEqual(inline_sampler_name(2, 3), "gp_trilinear_repeat_s3")
        self.assertEqual(inline_sampler_name(1 | 1 << 2 | 0 << 4 | 2 << 6, 2), "gp_linear_clampu_repeatv_mirrorw_s2")
        self.assertEqual(inline_sampler_name(1 | 3 << 2 | 3 << 4 | 3 << 6, 0), "gp_linear_mirroronce_s0")
        self.assertEqual(inline_sampler_name(0x100 | 1 | 0x54, 4), "gp_linear_clamp_compare_s4")
        with self.assertRaises(ParamError):
            inline_sampler_name(3, 0)

    def test_spec_lists_inline_samplers_not_bound_to_a_texture(self):
        common = {"m_TextureParams": [{"m_NameIndex": 0, "m_Index": 0, "m_SamplerIndex": 2, "m_Dim": 2,
                                       "m_MultiSampled": False}],
                  "m_Samplers": [{"sampler": 84, "bindPoint": 0}, {"sampler": 85, "bindPoint": 2}]}
        spec = build_spec({"names": {0: "_FontTex"}, "common": common}, {"cbuffers": [], "resources": []})
        self.assertEqual(spec["samplers"], [{"name": "gp_point_clamp_s0", "slot": 0}])
        self.assertEqual(build_spec({"names": {}, "common": {}}, {"cbuffers": [], "resources": []})["samplers"], [])


class VariantRecords(unittest.TestCase):
    # Vampire Survivors (6000.0.62f1): UberPost / FinalPost fragments list their inline samplers per variant as
    # ("", 4, bindPoint, state) and skinned sprites their bones as ("_SpriteBoneTransforms", 2, slot, arraysize)
    def test_kinds_2_and_4_parse(self):
        rec = parse_params(record([("_Grain_Texture", 0, 0, 0xFFFFFFFF, 4), ("", 4, 0, 85), ("", 4, 1, 0),
                                   ("_SpriteBoneTransforms", 2, 0, 1)]))
        self.assertEqual(rec["resources"], [("_Grain_Texture", "texture", 0, 0xFFFFFFFF, 4), ("", "sampler", 0, 85),
                                            ("", "sampler", 1, 0), ("_SpriteBoneTransforms", "buffer", 0, 1)])
        with self.assertRaises(ParamError):
            parse_params(record([("x", 3, 0, 0)]))

    def test_variant_inline_samplers_join_the_shared_ones(self):
        common = {"m_TextureParams": [{"m_NameIndex": 0, "m_Index": 0, "m_SamplerIndex": 3, "m_Dim": 2,
                                       "m_MultiSampled": False}],
                  "m_Samplers": [{"sampler": 85, "bindPoint": 0}]}
        variant = parse_params(record([("", 4, 1, 0), ("", 4, 2, 1), ("", 4, 0, 85), ("", 4, 3, 84)]))
        spec = build_spec({"names": {0: "_BlitTexture"}, "common": common}, variant)
        # slot 0 is listed twice (shared + variant): one sampler; slot 3 is the texture's own sampler
        self.assertEqual(spec["samplers"], [{"name": "gp_linear_clamp_s0", "slot": 0},
                                            {"name": "gp_point_repeat_s1", "slot": 1},
                                            {"name": "gp_linear_repeat_s2", "slot": 2}])

    def test_buffers_from_shared_and_variant_parameters(self):
        common = {"m_BufferParams": [{"m_NameIndex": 0, "m_Index": 4, "m_ArraySize": 1}]}
        variant = parse_params(record([("_SpriteBoneTransforms", 2, 0, 1)]))
        spec = build_spec({"names": {0: "element_buffer"}, "common": common}, variant)
        self.assertEqual(spec["buffers"], [{"name": "element_buffer", "slot": 4, "array_size": 1},
                                           {"name": "_SpriteBoneTransforms", "slot": 0, "array_size": 1}])
        with self.assertRaises(ParamError):
            build_spec({"names": {0: "u"}, "common": {"m_UAVParams": [{"m_NameIndex": 0}]}},
                       {"cbuffers": [], "resources": []})

    def test_strides_come_from_the_structured_declarations(self):
        # SHEX: version, length, dcl_resource_structured t0, 64 (opcode 162, 4 tokens), dcl_sampler s0 (90, 3), ret
        toks = [0x10050, 0, 162 | 4 << 24, 0x107000, 0, 64, 90 | 3 << 24, 0x106000, 0, 62 | 1 << 24]
        toks[1] = len(toks)
        shex = b"SHEX" + struct.pack("<I", 4 * len(toks)) + struct.pack("<%dI" % len(toks), *toks)
        dxbc = bytearray(b"DXBC" + b"\0" * 16 + struct.pack("<III", 1, 0, 1) + struct.pack("<I", 36)) + shex
        struct.pack_into("<I", dxbc, 24, len(dxbc))
        self.assertEqual(structured_strides(bytes(dxbc)), {0: 64})

    def test_reflection_lists_a_structured_buffer_with_its_stride(self):
        spec = {"cbuffers": [], "textures": [], "samplers": [],
                "buffers": [{"name": "_SpriteBoneTransforms", "slot": 0, "array_size": 1, "stride": 64}]}
        body = build_rdef(spec, 0xFFFE, 5)
        ncb, cb_off, nbind, bind_off = struct.unpack_from("<4I", body, 0)
        self.assertEqual((ncb, nbind), (1, 1))
        name_at, typ, ret, dim, samples, slot, count, _flags = struct.unpack_from("<8I", body, bind_off)
        self.assertEqual((typ, ret, dim, samples, slot, count), (SIT_STRUCTURED, 6, 1, 64, 0, 1))
        cb_name, nvars, _var_off, size, _cb_flags, cb_type = struct.unpack_from("<6I", body, cb_off)
        self.assertEqual((nvars, size, cb_type), (0, 64, 3))  # D3D_CT_RESOURCE_BIND_INFO: HLSLcc reads the stride
        self.assertEqual(body[cb_name:body.index(b"\0", cb_name)], b"_SpriteBoneTransforms")
        self.assertEqual(name_at, cb_name)

    def test_metal_record_binds_the_buffer_index(self):
        msl = ("struct _SpriteBoneTransforms_Type\n{\n    uint value[16];\n};\n\n"
               "vertex Mtl_VertexOut xlatMtlMain(\n"
               "    const device _SpriteBoneTransforms_Type *_SpriteBoneTransforms [[ buffer(3) ]],\n"
               "    const device unused_Type *other [[ buffer(4) ]])\n")
        spec = {"cbuffers": [], "textures": [], "samplers": [{"name": "gp_point_clamp_s0", "slot": 0}],
                "buffers": [{"name": "_SpriteBoneTransforms", "slot": 0, "array_size": 1, "stride": 64},
                            {"name": "_NotRead", "slot": 1, "array_size": 1, "stride": 16}]}
        rec = metal_param_record(msl, spec, "progVertex")
        self.assertEqual(parse_params(rec)["resources"], [("_SpriteBoneTransforms", "buffer", 3, 1)])
        self.assertEqual(canonical_params(rec)["buffers"], {"_SpriteBoneTransforms": (3, 1)})


    def test_skinned_sprite_bone_channels_map_to_metal_attributes(self):
        from gameport.metal import metal_input_map
        msl = ("    float3 POSITION0 [[ attribute(0) ]] ;\n    float4 BLENDWEIGHTS0 [[ attribute(3) ]] ;\n"
               "    uint4 BLENDINDICES0 [[ attribute(4) ]] ;\n")
        d3d = struct.pack("<II", 1 | 1 << 12 | 1 << 13, 3) + struct.pack("<6i", 0, 0, 12, 29, 13, 30)
        self.assertEqual(metal_input_map(d3d, msl, "progVertex"),
                         struct.pack("<II", 1 | 1 << 12 | 1 << 13, 3) + struct.pack("<6i", 0, 13, 12, 16, 13, 17))

@unittest.skipUnless(LANTERN_WIN.is_file() and LANTERN_MAC.is_file() and UNITY_6000_3.is_dir()
                     and os.access(translate.DEFAULT_HLSLCC, os.X_OK),
                     "the Lantern Run Windows and Mac builds, Unity 6000.3.24f1 or HLSLcc is missing")
class StructuredBuffersAgainstUnityMac(unittest.TestCase):
    def test_physics2d_debug_shaders_match_unitys_mac_build(self):
        from gameport.layouts import Layouts
        from gameport.metal import compare_params
        from gameport.shader_model import Shader
        from gameport.typetree import SerializedFile
        tree = Layouts(UNITY_6000_3).release_tree(48)

        def shaders(path):
            sf = SerializedFile(str(path))
            out = {}
            for pid, o in sf.objects.items():
                if o["class_id"] == 48:
                    sh = Shader(sf.read_object(pid, tree))
                    if sh.name.startswith("Hidden/Physics2D/SDF_"):
                        out[sh.name] = sh
            return out

        win, mac = shaders(LANTERN_WIN), shaders(LANTERN_MAC)
        self.assertTrue(win)
        for name, sh in win.items():
            ours = [p for p in sh.programs() if p["platform"] == 4]
            theirs = [p for p in mac[name].programs() if p["platform"] == 14]
            self.assertEqual(len(ours), len(theirs), name)
            for d3d, ref in zip(ours, theirs):
                msl, spec = translate.translate_program(sh, d3d)
                key_msl = translate.metal_text(mac[name].entries[14][ref["blob_index"]])
                ok = canonical_params(metal_param_record(msl, spec, d3d["stage"]))
                key = canonical_params(mac[name].entries[14][ref["param_index"]], ref["common"], ref["names"])
                self.assertEqual(ok["buffers"], key["buffers"], name)
                self.assertEqual([d for d in compare_params(ok, key) if d[0] in ("bindings", "textures", "buffers")],
                                 [], name)
                for decl in re.findall(r"struct element_buffer_Type\n\{\n.*?\n\}", key_msl, re.S):
                    self.assertIn(decl, msl, name)


@unittest.skipUnless(BUILTIN_2020.is_file() and UNITY_2020.is_dir() and os.access(translate.DEFAULT_HLSLCC, os.X_OK),
                     "the 2020.3 video test build, Unity 2020.3.25f1 or HLSLcc is missing")
class UIShader2020(unittest.TestCase):
    def test_inline_samplers_become_metal_constants(self):
        from gameport.layouts import Layouts
        from gameport.shader_model import Shader, gpu_platform
        from gameport.typetree import SerializedFile
        tree = Layouts(UNITY_2020).release_tree(48)
        sf = SerializedFile(str(BUILTIN_2020))
        objs = (sf.read_object(pid, tree) for pid, o in sf.objects.items() if o["class_id"] == 48)
        obj = next(o for o in objs if Shader(o).name == "Hidden/Internal-UIRDefault")
        sh, ps = Shader(obj), obj["m_ParsedForm"]["m_SubShaders"][0]["m_Passes"][0]
        prog = ps["progFragment"]
        sp = next(s for s in prog["m_SubPrograms"] if gpu_platform(s["m_GpuProgramType"]) == 4)
        pr = {"stage": "progFragment", "gpu_type": sp["m_GpuProgramType"], "blob_index": sp["m_BlobIndex"],
              "param_index": None, "common": prog["m_CommonParameters"], "names": {i: n for n, i in ps["m_NameIndices"]}}
        msl, _spec = translate.translate_program(sh, pr)
        self.assertNotIn("UnknownResource", msl)
        # the same sampler states Unity's own 2020.3 Mac build of this shader has
        self.assertIn("constexpr sampler gp_point_clamp_s0(filter::nearest,address::clamp_to_edge);", msl)
        self.assertIn("constexpr sampler gp_linear_clamp_s1(filter::linear,mip_filter::nearest,address::clamp_to_edge);",
                      msl)
        self.assertEqual(sorted(re.findall(r"sampler (\w+) \[\[ sampler \((\d+)\) \]\]", msl)),
                         [("sampler_CustomTex", "1"), ("sampler_FontTex", "0"), ("sampler_GradientSettingsTex", "2")])


if __name__ == "__main__":
    unittest.main()
