// Game Porter helper build: converter/gameport/video_shader.py runs it headless, once per Unity version, on a copy of this
// project. It builds a tiny Mac player (Mono, Metal only) whose unity_builtin_extra carries the Mac video shader.
// Compiles on Unity 2020.3 and 6000.x: NamedBuildTarget from 2021.2 on, the BuildTargetGroup overload before it.
using System;
using UnityEditor;
using UnityEditor.Build.Reporting;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.Rendering;
using UnityEngine.Video;

public static class GamePorterVideoShader
{
    const string Marker = "GAMEPORTER VIDEO SHADER: ";
    const string VideoShader = "Hidden/VideoDecodeOSX";
    const string ScenePath = "Assets/HelperBuild.unity";
    const string GraphicsSettingsPath = "ProjectSettings/GraphicsSettings.asset";

    // Entry point (-executeMethod GamePorterVideoShader.Build). Prints exactly one marker line and always exits.
    public static void Build()
    {
        string failure;
        try
        {
            failure = Run();
        }
        catch (Exception e)
        {
            failure = e.GetType().Name + ": " + e.Message;
        }
        Debug.Log(Marker + (failure == null ? "ok" : "failed " + failure.Replace('\r', ' ').Replace('\n', ' ')));
        EditorApplication.Exit(failure == null ? 0 : 1);
    }

    // Returns null on success, else the reason.
    static string Run()
    {
        string output = Environment.GetEnvironmentVariable("GAMEPORT_VIDEO_SHADER_OUTPUT");
        if (string.IsNullOrEmpty(output))
            return "GAMEPORT_VIDEO_SHADER_OUTPUT is not set";

        var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        new GameObject("Camera").AddComponent<Camera>();
        new GameObject("Video").AddComponent<VideoPlayer>(); // pulls the video module into the build

        string notIncluded = AlwaysInclude(VideoShader);
        if (notIncluded != null)
            return notIncluded;

#if UNITY_2021_2_OR_NEWER
        PlayerSettings.SetScriptingBackend(UnityEditor.Build.NamedBuildTarget.Standalone, ScriptingImplementation.Mono2x);
#else
        PlayerSettings.SetScriptingBackend(BuildTargetGroup.Standalone, ScriptingImplementation.Mono2x);
#endif
        PlayerSettings.SetUseDefaultGraphicsAPIs(BuildTarget.StandaloneOSX, false);
        PlayerSettings.SetGraphicsAPIs(BuildTarget.StandaloneOSX, new[] { GraphicsDeviceType.Metal });

        if (!EditorSceneManager.SaveScene(scene, ScenePath))
            return "could not save " + ScenePath;
        EditorBuildSettings.scenes = new[] { new EditorBuildSettingsScene(ScenePath, true) };
        AssetDatabase.SaveAssets();

        var report = BuildPipeline.BuildPlayer(new BuildPlayerOptions
        {
            scenes = new[] { ScenePath },
            locationPathName = output,
            target = BuildTarget.StandaloneOSX,
            targetGroup = BuildTargetGroup.Standalone,
            options = BuildOptions.None
        });
        var summary = report.summary;
        if (summary.result != BuildResult.Succeeded)
            return "build " + summary.result + " with " + summary.totalErrors + " error(s)";
        return null;
    }

    // Adds the shader to GraphicsSettings' always-included shaders (once). Returns null on success, else the reason.
    static string AlwaysInclude(string name)
    {
        var shader = Shader.Find(name);
        if (shader == null)
            return "Shader.Find(\"" + name + "\") found nothing in this Unity install";
        var assets = AssetDatabase.LoadAllAssetsAtPath(GraphicsSettingsPath);
        if (assets == null || assets.Length == 0 || assets[0] == null)
            return "could not load " + GraphicsSettingsPath;
        var settings = new SerializedObject(assets[0]);
        var list = settings.FindProperty("m_AlwaysIncludedShaders");
        if (list == null || !list.isArray)
            return "m_AlwaysIncludedShaders is missing from " + GraphicsSettingsPath;
        for (int i = 0; i < list.arraySize; i++)
        {
            if (list.GetArrayElementAtIndex(i).objectReferenceValue == shader)
                return null;
        }
        int at = list.arraySize;
        list.InsertArrayElementAtIndex(at);
        list.GetArrayElementAtIndex(at).objectReferenceValue = shader;
        settings.ApplyModifiedPropertiesWithoutUndo();
        return null;
    }
}
