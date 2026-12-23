// bsmesh: load an STL exactly as Bambu Studio does on import and dump the mesh it ends up with.
//
// Usage: bsmesh in.stl [out.bin]
//   stdout: last line is JSON with Bambu Studio's counts (non_manifold_edges, open_edges, has_reversed_faces) and admesh stats.
//   stderr: Bambu Studio's own "reversed-faces:" log lines (ray summary, back-facing hits), plus warnings and errors.
//   out.bin: "BSNM0001", uint32 vertex count, uint32 face count, float32 xyz per vertex, int32 abc per face.

#include <admesh/stl.h>
#include <libslic3r/MeshDiagnostics.hpp>

#include <boost/log/core.hpp>
#include <boost/log/expressions.hpp>
#include <boost/log/trivial.hpp>

#include <cstdint>
#include <cstdio>

#ifndef BAMBU_COMMIT
#define BAMBU_COMMIT ""
#endif

// Copy of the static trianglemesh_repair_on_import() in BambuStudio src/libslic3r/TriangleMesh.cpp
// (commit b249cd6ac and later), minus its trace logging. TriangleMesh::ReadSTLFile(path, repair=true)
// runs it on every STL import. Keep it in sync if Bambu Studio changes it.
static void repairOnImport(stl_file &stl)
{
    // admesh fails when repairing empty meshes
    if (stl.stats.number_of_facets == 0)
        return;

    // checking exact
    stl_check_facets_exact(&stl);
    stl.stats.facets_w_1_bad_edge = (stl.stats.connected_facets_2_edge - stl.stats.connected_facets_3_edge);
    stl.stats.facets_w_2_bad_edge = (stl.stats.connected_facets_1_edge - stl.stats.connected_facets_2_edge);
    stl.stats.facets_w_3_bad_edge = (stl.stats.number_of_facets - stl.stats.connected_facets_1_edge);

    // checking nearby
    float tolerance = (float)stl.stats.shortest_edge;
    float increment = (float)stl.stats.bounding_diameter / 10000.0f;
    int iterations = 2;
    if (stl.stats.connected_facets_3_edge < int(stl.stats.number_of_facets)) {
        // Not a manifold, some triangles have unconnected edges.
        for (int i = 0; i < iterations; ++ i) {
            if (stl.stats.connected_facets_3_edge < int(stl.stats.number_of_facets)) {
                // Still not a manifold, some triangles have unconnected edges.
                stl_check_facets_nearby(&stl, tolerance);
                tolerance += increment;
            } else {
                break;
            }
        }
    }

    // remove_unconnected
    if (stl.stats.connected_facets_3_edge < (int)stl.stats.number_of_facets)
        stl_remove_unconnected_facets(&stl);

    // fill_holes: disabled in Bambu Studio

    // normal_directions
    stl_fix_normal_directions(&stl);
    // normal_values
    stl_fix_normal_values(&stl);
    // always calculate the volume and reverse all normals if volume is negative
    stl_calculate_volume(&stl);
    // neighbors
    stl_verify_neighbors(&stl);

    //FIXME The admesh repair function may break the face connectivity, rather refresh it here as the slicing code relies on it.
    if (auto nr_degenerated = stl.stats.degenerate_facets; stl.stats.number_of_facets > 0 && nr_degenerated > 0)
        stl_check_facets_exact(&stl);
}

static bool writeMesh(const char *path, const indexed_triangle_set &its)
{
    FILE *f = fopen(path, "wb");
    if (!f)
        return false;
    uint32_t counts[2] = { uint32_t(its.vertices.size()), uint32_t(its.indices.size()) };
    bool ok = fwrite("BSNM0001", 1, 8, f) == 8 && fwrite(counts, sizeof(counts), 1, f) == 1;
    for (const stl_vertex &v : its.vertices)
        ok = ok && fwrite(v.data(), sizeof(float), 3, f) == 3;
    for (const stl_triangle_vertex_indices &t : its.indices)
        ok = ok && fwrite(t.data(), sizeof(int32_t), 3, f) == 3;
    return fclose(f) == 0 && ok;
}

int main(int argc, char **argv)
{
    if (argc < 2 || argc > 3) {
        fprintf(stderr, "usage: %s in.stl [out.bin]\n", argv[0]);
        return 2;
    }

    // admesh logs every repair at info level; keep warnings and errors. (The reversed-faces test's info lines,
    // the same ones `bambu-studio --debug 5` writes, go to stderr from log_stub.cpp.)
    boost::log::core::get()->set_filter(boost::log::trivial::severity >= boost::log::trivial::warning);

    stl_file stl;
    if (!stl_open(&stl, argv[1])) {
        fprintf(stderr, "bsmesh: can't read %s\n", argv[1]);
        return 2;
    }
    const int originalFacets = int(stl.stats.number_of_facets);
    repairOnImport(stl);

    indexed_triangle_set its;
    stl_generate_shared_vertices(&stl, its);
    // What fill_initial_stats() in TriangleMesh.cpp runs on import: edge counts, then the reversed-faces test
    // (BS's "Error: reversed faces detected" in the object list).
    const Slic3r::MeshDiagnosticStats diag = Slic3r::its_quick_diagnostics(its);

    if (argc == 3 && !writeMesh(argv[2], its)) {
        fprintf(stderr, "bsmesh: can't write %s\n", argv[2]);
        return 2;
    }

    const stl_stats &s = stl.stats;
    printf("{\"bambu_commit\": \"%s\", \"original_facets\": %d, \"facets\": %zu, \"vertices\": %zu, "
           "\"non_manifold_edges\": %zu, \"open_edges\": %zu, \"same_direction_edges\": %zu, "
           "\"has_reversed_faces\": %s, \"volume\": %.6f, "
           "\"degenerate_facets\": %d, \"edges_fixed\": %d, \"facets_removed\": %d, "
           "\"facets_reversed\": %d, \"backwards_edges\": %d, \"shortest_edge\": %.9g}\n",
           BAMBU_COMMIT, originalFacets, its.indices.size(), its.vertices.size(),
           diag.non_manifold_edges, diag.open_edges, diag.same_direction_edges,
           diag.has_reversed_faces ? "true" : "false", s.volume,
           s.degenerate_facets, s.edges_fixed, s.facets_removed,
           s.facets_reversed, s.backwards_edges, s.shortest_edge);
    return 0;
}
