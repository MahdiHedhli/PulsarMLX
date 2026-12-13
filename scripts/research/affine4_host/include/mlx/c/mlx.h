/* Minimal ABI for the host-only double. Never include this in a native build. */
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
typedef int mlx_dtype;
typedef int mlx_device_type;
typedef void (*mlx_error_handler_func)(const char *, void *);
enum { MLX_CPU=0, MLX_GPU=1, MLX_UINT16=2, MLX_UINT32=3, MLX_BFLOAT16=12 };
typedef struct { void *ctx; } mlx_array;
typedef struct { void *ctx; } mlx_stream;
typedef struct { void *ctx; } mlx_device;
typedef struct { void *ctx; } mlx_vector_array;
typedef struct { void *ctx; } mlx_vector_string;
typedef struct { void *ctx; } mlx_fast_metal_kernel_config;
typedef struct { void *ctx; } mlx_fast_metal_kernel;
void mlx_set_error_handler(mlx_error_handler_func h,void *d,void(*destroy)(void*));
mlx_device mlx_device_new_type(mlx_device_type t,int index);
mlx_stream mlx_stream_new_device(mlx_device d);
int mlx_stream_get_device(mlx_device*d,mlx_stream s);
int mlx_device_get_type(mlx_device_type*t,mlx_device d);
int mlx_device_free(mlx_device d);
int mlx_stream_free(mlx_stream s);
int mlx_get_peak_memory(size_t*n);
int mlx_synchronize(mlx_stream s);
mlx_array mlx_array_new_data(const void *data,const int *shape,int dims,mlx_dtype t);
mlx_vector_string mlx_vector_string_new_data(const char** v,size_t n);
mlx_vector_array mlx_vector_array_new_data(const mlx_array *a,size_t n);
mlx_vector_array mlx_vector_array_new(void);
mlx_fast_metal_kernel_config mlx_fast_metal_kernel_config_new(void);
mlx_fast_metal_kernel mlx_fast_metal_kernel_new(const char*n,mlx_vector_string i,mlx_vector_string o,const char*b,const char*h,bool e,bool atomic);
int mlx_fast_metal_kernel_config_add_output_arg(mlx_fast_metal_kernel_config c,const int*s,size_t n,mlx_dtype t);
int mlx_fast_metal_kernel_config_set_grid(mlx_fast_metal_kernel_config c,int x,int y,int z);
int mlx_fast_metal_kernel_config_set_thread_group(mlx_fast_metal_kernel_config c,int x,int y,int z);
int mlx_fast_metal_kernel_apply(mlx_vector_array*v,mlx_fast_metal_kernel k,mlx_vector_array in,mlx_fast_metal_kernel_config c,mlx_stream s);
size_t mlx_vector_array_size(mlx_vector_array v);
int mlx_vector_array_get(mlx_array*out,mlx_vector_array v,size_t i);
size_t mlx_array_size(mlx_array a);
mlx_dtype mlx_array_dtype(mlx_array a);
int mlx_view(mlx_array*out,mlx_array in,mlx_dtype t,mlx_stream s);
int mlx_array_eval(mlx_array a);
const uint16_t* mlx_array_data_uint16(mlx_array a);
int mlx_array_free(mlx_array a);
int mlx_vector_array_free(mlx_vector_array v);
int mlx_vector_string_free(mlx_vector_string v);
void mlx_fast_metal_kernel_free(mlx_fast_metal_kernel k);
void mlx_fast_metal_kernel_config_free(mlx_fast_metal_kernel_config c);
