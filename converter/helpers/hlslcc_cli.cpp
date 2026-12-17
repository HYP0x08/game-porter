// Minimal command-line driver: translate one DXBC container to Metal (or GLSL) with Unity's HLSLcc.
// Built by build_hlslcc.sh. Usage: hlslcc_cli <in.dxbc> <out.metal> [flags-hex] [lang: metal|glsl]
// Reflection callbacks (bindings, constants) are printed to stderr as "#bind ..." lines.
#include "hlslcc.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>

class PrintReflection : public HLSLccReflection
{
public:
    void OnDiagnostics(const std::string &error, int line, bool isError) override
    { std::cerr << (isError ? "#error " : "#diag ") << line << " " << error << "\n"; }
    void OnInputBinding(const std::string &name, int bindIndex) override
    { std::cerr << "#bind input " << name << " " << bindIndex << "\n"; }
    bool OnConstantBuffer(const std::string &name, size_t bufferSize, size_t memberCount) override
    { std::cerr << "#bind cbuffer " << name << " size=" << bufferSize << " members=" << memberCount << "\n"; return true; }
    bool OnConstant(const std::string &name, int bindIndex, SHADER_VARIABLE_TYPE cType, int rows, int cols, bool isMatrix, int arraySize, bool isUsed) override
    { std::cerr << "#bind const " << name << " offset=" << bindIndex << " type=" << cType << " " << rows << "x" << cols << (isMatrix ? " matrix" : "") << " array=" << arraySize << (isUsed ? "" : " unused") << "\n"; return true; }
    void OnConstantBufferBinding(const std::string &name, int bindIndex) override
    { std::cerr << "#bind cbuffer-slot " << name << " " << bindIndex << "\n"; }
    void OnTextureBinding(const std::string &name, int bindIndex, int samplerIndex, bool multisampled, HLSLCC_TEX_DIMENSION dim, bool isUAV) override
    { std::cerr << "#bind texture " << name << " tex=" << bindIndex << " sampler=" << samplerIndex << " dim=" << dim << (isUAV ? " uav" : "") << "\n"; }
    void OnBufferBinding(const std::string &name, int bindIndex, bool isUAV) override
    { std::cerr << "#bind buffer " << name << " " << bindIndex << (isUAV ? " uav" : "") << "\n"; }
    void OnVertexProgramOutput(const std::string& name, const std::string& semantic, int semanticIndex) override
    { std::cerr << "#bind vsout " << name << " " << semantic << semanticIndex << "\n"; }
    void OnFragmentOutputDeclaration(int numComponents, int outputIndex) override
    { std::cerr << "#bind fsout " << outputIndex << " comps=" << numComponents << "\n"; }
};

int main(int argc, char **argv)
{
    if (argc < 3) { std::cerr << "usage: hlslcc_cli <in.dxbc> <out> [flags-hex] [metal|glsl]\n"; return 2; }
    std::ifstream in(argv[1], std::ios::binary);
    std::stringstream ss; ss << in.rdbuf();
    std::string bytes = ss.str();
    unsigned int flags = argc > 3 ? (unsigned int)strtoul(argv[3], nullptr, 16) : 0;
    GLLang lang = (argc > 4 && strcmp(argv[4], "glsl") == 0) ? LANG_DEFAULT : LANG_METAL;

    GlExtensions ext = {};
    GLSLCrossDependencyData deps;
    HLSLccSamplerPrecisionInfo precision;
    PrintReflection refl;
    GLSLShader result;
    int ok = TranslateHLSLFromMem(bytes.data(), flags, lang, &ext, &deps, precision, refl, &result);
    if (!ok) { std::cerr << "#fail translation returned 0\n"; return 1; }
    std::ofstream out(argv[2], std::ios::binary);
    out << result.sourceCode;
    std::cerr << "#ok type=" << result.shaderType << " bytes=" << result.sourceCode.size() << "\n";
    return 0;
}
