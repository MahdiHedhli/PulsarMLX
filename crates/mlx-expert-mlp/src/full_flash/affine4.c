/* Direct packed affine-4 projection. The input/output are BF16, the MAC is F32.
 * The caller owns the same-thread stream. This bridge owns each returned handle
 * and reports operation and teardown events before a later MLX-C call can replace
 * the thread-local error message. */
#include "mlx/c/mlx.h"
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef int (*event_fn)(void *, const char *, int, bool);

/* A stringized expression names the precise operation in the Rust error. */
#define CHECK(call) do { rc = event(events, #call, (call), false); if (rc) goto done; } while (0)
#define REQUIRE(label, condition) do { rc = event(events, label, (condition) ? 0 : 2, false); if (rc) goto done; } while (0)
#define RELEASE(handle, call) do { if ((handle).ctx && event(events, #call, (call), true)) release_failed = true; } while (0)

struct affine_hold {
    mlx_device d;
    mlx_array args[4], val, bits;
    mlx_vector_string in, out;
    mlx_vector_array inputs, vals;
    mlx_fast_metal_kernel_config config;
    mlx_fast_metal_kernel kernel;
};

static bool release_affine4(struct affine_hold *h, event_fn event, void *events) {
    bool release_failed = false;
    RELEASE(h->bits, mlx_array_free(h->bits));
    RELEASE(h->val, mlx_array_free(h->val));
    if (h->kernel.ctx) {
        mlx_fast_metal_kernel_free(h->kernel);
        if (event(events, "mlx_fast_metal_kernel_free", 0, true)) release_failed = true;
    }
    if (h->config.ctx) {
        mlx_fast_metal_kernel_config_free(h->config);
        if (event(events, "mlx_fast_metal_kernel_config_free", 0, true)) release_failed = true;
    }
    RELEASE(h->vals, mlx_vector_array_free(h->vals));
    RELEASE(h->inputs, mlx_vector_array_free(h->inputs));
    RELEASE(h->out, mlx_vector_string_free(h->out));
    RELEASE(h->in, mlx_vector_string_free(h->in));
    for (int i = 3; i >= 0; --i) RELEASE(h->args[i], mlx_array_free(h->args[i]));
    RELEASE(h->d, mlx_device_free(h->d));
    return release_failed;
}
void studio017_affine4_release_quiesced(void *payload, event_fn event) {
    (void) release_affine4(payload, event, NULL);
    free(payload);
}

#if defined(PULSAR_GLM_SEQUENCE) || defined(PULSAR_DIAGNOSTIC)
#define ROW_LIMIT 4096
#else
#define ROW_LIMIT 64
#endif
int studio017_affine4_checked_v2(const uint16_t *x, const void *words, const void *scales,
                              const void *biases, int cols, int rows, uint16_t *dst,
                              mlx_stream s, event_fn event, void *events, void **retained) {
    if (!retained) return 1;
    *retained = NULL;
    if (!event || !x || !words || !scales || !biases || !dst || !s.ctx ||
        cols < 64 || cols > 4096 || cols % 64 || rows < 1 || rows > ROW_LIMIT) return 1;
    mlx_device d = {0};
    mlx_device_type type = MLX_CPU;
    mlx_array args[4] = {{0}}, val = {0}, bits = {0};
    mlx_vector_string in = {0}, out = {0};
    mlx_vector_array inputs = {0}, vals = {0};
    mlx_fast_metal_kernel_config c = {0};
    mlx_fast_metal_kernel kernel = {0};
    struct affine_hold *standby = NULL;
    bool submitted = false, sync_attempted = false, quiescent = false, release_failed = false;
    int rc = 0, packed[2] = {rows, cols / 8}, meta[2] = {rows, cols / 64};
    const char *ins[4] = {"act", "packed", "scale", "bias"}, *outs[1] = {"answer"};
    const char *body = "uint r=thread_position_in_grid.x; float v[8]={0.0f};"
        "for(int j=0;j<act_shape[0];j+=8){uint word=packed[r*(act_shape[0]/8)+j/8];"
        "float sc=float(scale[r*(act_shape[0]/64)+j/64]);float bi=float(bias[r*(act_shape[0]/64)+j/64]);"
        "for(int k=0;k<8;++k){float w=fma(float((word>>(4*k))&15u),sc,bi);v[k]=fma(float(act[j+k]),w,v[k]);}}"
        "answer[r]=bfloat16_t(((v[0]+v[4])+(v[2]+v[6]))+((v[1]+v[5])+(v[3]+v[7])));";

    CHECK(mlx_stream_get_device(&d, s));
    REQUIRE("stream device handle", d.ctx);
    CHECK(mlx_device_get_type(&type, d));
    REQUIRE("borrowed stream is GPU", type == MLX_GPU);
    rc = event(events, "mlx_device_free(stream device query)", mlx_device_free(d), true);
    d.ctx = NULL; /* The release was attempted; never issue a second free. */
    if (rc) goto done;
    args[0] = mlx_array_new_data(x, &cols, 1, MLX_BFLOAT16);
    REQUIRE("mlx_array_new_data(activation)", args[0].ctx);
    args[1] = mlx_array_new_data(words, packed, 2, MLX_UINT32);
    REQUIRE("mlx_array_new_data(packed)", args[1].ctx);
    args[2] = mlx_array_new_data(scales, meta, 2, MLX_BFLOAT16);
    REQUIRE("mlx_array_new_data(scale)", args[2].ctx);
    args[3] = mlx_array_new_data(biases, meta, 2, MLX_BFLOAT16);
    REQUIRE("mlx_array_new_data(bias)", args[3].ctx);
    in = mlx_vector_string_new_data(ins, 4);
    REQUIRE("mlx_vector_string_new_data(inputs)", in.ctx);
    out = mlx_vector_string_new_data(outs, 1);
    REQUIRE("mlx_vector_string_new_data(outputs)", out.ctx);
    inputs = mlx_vector_array_new_data(args, 4);
    REQUIRE("mlx_vector_array_new_data(inputs)", inputs.ctx);
    vals = mlx_vector_array_new();
    REQUIRE("mlx_vector_array_new(outputs)", vals.ctx);
    c = mlx_fast_metal_kernel_config_new();
    REQUIRE("mlx_fast_metal_kernel_config_new", c.ctx);
    kernel = mlx_fast_metal_kernel_new("studio017_affine4_dot", in, out, body, "", true, false);
    REQUIRE("mlx_fast_metal_kernel_new", kernel.ctx);

    CHECK(mlx_fast_metal_kernel_config_add_output_arg(c, &rows, 1, MLX_BFLOAT16));
    CHECK(mlx_fast_metal_kernel_config_set_grid(c, rows, 1, 1));
    CHECK(mlx_fast_metal_kernel_config_set_thread_group(c, rows < 32 ? rows : 32, 1, 1));
    // Allocate before this invocation can enqueue any GPU work.
    standby = malloc(sizeof(*standby));
    REQUIRE("allocate emergency handle bundle", standby);
    submitted = true;
    CHECK(mlx_fast_metal_kernel_apply(&vals, kernel, inputs, c, s));
    REQUIRE("mlx_vector_array_size(outputs)", mlx_vector_array_size(vals) == 1);
    CHECK(mlx_vector_array_get(&val, vals, 0));
    REQUIRE("mlx_array_size(output)", mlx_array_size(val) == (size_t)rows);
    REQUIRE("mlx_array_dtype(output)", mlx_array_dtype(val) == MLX_BFLOAT16);
    CHECK(mlx_view(&bits, val, MLX_UINT16, s));
    CHECK(mlx_array_eval(bits));
    sync_attempted = true;
    CHECK(mlx_synchronize(s));
    quiescent = true;
    const uint16_t *result = mlx_array_data_uint16(bits);
    REQUIRE("mlx_array_data_uint16", result);
    memcpy(dst, result, rows * sizeof(*dst));

done:
    if (submitted && !sync_attempted) {
        quiescent = event(events, "mlx_synchronize(affine4 error drain)", mlx_synchronize(s), true) == 0;
        if (!quiescent) release_failed = true;
    }
    struct affine_hold bundle = {
        .d = d, .val = val, .bits = bits, .in = in, .out = out,
        .inputs = inputs, .vals = vals, .config = c, .kernel = kernel
    };
    memcpy(bundle.args, args, sizeof(args));
    if (submitted && !quiescent) {
        /* MLX-C returns one error code for exceptions before or after a wait.
         * Do not infer completion. Transfer the complete bundle to the caller. */
        *standby = bundle;
        *retained = standby;
    } else {
        free(standby);
        if (release_affine4(&bundle, event, events)) release_failed = true;
    }
    return rc ? rc : (release_failed ? 4 : 0);
}
