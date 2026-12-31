// Portable affine EC walk engine. This implementation prioritizes correctness;
// CPU, CUDA and Metal share the fixed-width arithmetic and walk transition in
// ec_core.h. Compile as C++17 with -x c++ (GCC, Clang, MSVC), as CUDA with
// nvcc -x cu, or for Metal through engine_metal.mm on macOS.
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>
#include <system_error>
#include <thread>
#include <unordered_map>
#include <vector>
#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif
#ifdef __CUDACC__
#include <cuda_runtime.h>
#endif
#ifdef _OPENMP
#include <omp.h>
#endif
// Windows RPC headers define small as char; the EC core uses small() as a
// function name. Keep that platform macro out of the arithmetic headers.
#ifdef small
#undef small
#endif
#include "ec_core.h"
#include "fast131_host.h"

namespace ecc {
constexpr std::size_t JOB_BYTES = 6568;
// ECCJOB04 appends walk parameters and the escape jump to an ECCJOB03 body.
constexpr std::size_t JOB4_BYTES = JOB_BYTES + 16 + 192;
constexpr std::size_t STATE_BYTES = 216;
constexpr std::uint32_t MAX_LANES = 4096;
constexpr std::uint32_t MAX_ROUND_STEPS = 1048576;
static_assert(sizeof(State) == STATE_BYTES, "unexpected state layout");

// Walk selection beyond the published walk (see fast131.h). walk == 2 is the
// ECCJOB03 walk; ECCJOB04 selects 3 (x-only) or 4 (x-only, negation map).
struct JobExt {
    std::uint32_t walk = f131::WALK_V2, table_log2 = 5, anchor_log2 = 10, dp_shift = 64;
    Jump escape{};
};

#ifdef ECC_METAL
// Defined in engine_metal.mm, which includes this file.
void run_metal(const Job& job, std::vector<State>& states,
               std::vector<int>& errors);
// False when the curve has no specialised arithmetic.
bool run_metal_fast(const Job& job, const JobExt& ext,
                    std::vector<State>& states, std::vector<int>& errors,
                    bool& soft_mul32);
std::vector<std::string> metal_devices();
std::string metal_source();
std::string fast_metal_source(bool soft_mul32 = false);
#endif

#ifdef __CUDACC__
// Occupancy caps were measured on sm_120 (RTX PRO 6000, koblitz-41 walk):
// ECC_WALK_MIN_BLOCKS=6 spills ~10KB/thread (13.7 -> 10.8 Msteps/s) and 3
// is within noise of the compiler default, so the default is 0 (no bound).
#ifndef ECC_WALK_MIN_BLOCKS
#define ECC_WALK_MIN_BLOCKS 0
#endif
#if ECC_WALK_MIN_BLOCKS > 0
__global__ void __launch_bounds__(128, ECC_WALK_MIN_BLOCKS)
#else
__global__ void
#endif
walk_kernel(const Job* job, State* states, int* errors) {
    const std::uint32_t index = blockIdx.x * blockDim.x + threadIdx.x;
    if (index < job->lanes)
        errors[index] = walk_lane_any(*job, states[index], job->steps_per_round);
}

// Split variants: one kernel inlining both walks tops out at 255 registers
// (12.5% occupancy), and a v2-only job still pays the negation walk's
// register pressure. walk_kernel_v2 inlines just the adding walk (200
// registers, 800B stack on sm_120) and stages the 6560-byte job (curve
// constants plus the 32-jump table every step reads) in shared memory
// instead of re-reading it from L2 on every transition.
__global__ void walk_kernel_v2(const Job* job, State* states, int* errors) {
    __shared__ alignas(16) char shared_job[sizeof(Job)];
    static_assert(sizeof(Job) % 16 == 0, "job copy uses 16-byte words");
    for (std::uint32_t i = threadIdx.x; i < sizeof(Job) / 16; i += blockDim.x)
        reinterpret_cast<uint4*>(shared_job)[i] = reinterpret_cast<const uint4*>(job)[i];
    __syncthreads();
    const Job& j = *reinterpret_cast<const Job*>(shared_job);
    const std::uint32_t index = blockIdx.x * blockDim.x + threadIdx.x;
    if (index < j.lanes)
        errors[index] = walk_lane(j, states[index], j.steps_per_round);
}
#endif

#ifdef __CUDACC__
// Lanes per thread for the specialised kernels (one shared inversion each).
// K=4 is the portable default; ECC_FAST_LANES may raise it to 8 or 16 on
// cards with register and local-memory headroom, amortising the inversion
// over more lanes (the vendored ECC2K-130 client runs 16).
template <class FD, int K>
__global__ void fast_kernel(const typename FD::C* ctx, const f131::Entry<FD>* table,
                            const f131::Params* params, f131::Lane<FD>* lanes,
                            std::uint32_t total, std::uint32_t steps) {
    const std::uint32_t thread = blockIdx.x * blockDim.x + threadIdx.x;
    f131::gpu_chunk<FD, K>(*ctx, table, *params, lanes, total, thread * K, steps);
}
#endif

std::vector<std::uint8_t> read_file(const std::string& path, std::size_t maximum) {
    std::ifstream input(path, std::ios::binary | std::ios::ate);
    if (!input) throw std::runtime_error("cannot open input file: " + path);
    const std::streamoff size = input.tellg();
    if (size < 0 || std::uint64_t(size) > maximum)
        throw std::runtime_error("input file exceeds permitted size: " + path);
    std::vector<std::uint8_t> data(static_cast<std::size_t>(size));
    input.seekg(0);
    if (!data.empty() && !input.read(reinterpret_cast<char*>(data.data()), size))
        throw std::runtime_error("failed reading input file: " + path);
    return data;
}
struct Reader {
    const std::vector<std::uint8_t>& data;
    std::size_t pos = 0;
    std::uint32_t u32() {
        if (data.size() - pos < 4) throw std::runtime_error("truncated u32");
        std::uint32_t v = 0;
        for (int i = 0; i < 4; ++i) v |= std::uint32_t(data[pos++]) << (i * 8);
        return v;
    }
    std::uint64_t u64() {
        const std::uint64_t low = u32(), high = u32();
        return low | (high << 32);
    }
    UInt384 integer() {
        UInt384 r{};
        for (int i = 0; i < WORDS; ++i) r.w[i] = u32();
        return r;
    }
};
void append_u32(std::vector<std::uint8_t>& data, std::uint32_t n) {
    for (int i = 0; i < 4; ++i) data.push_back(std::uint8_t(n >> (i * 8)));
}
void append_u64(std::vector<std::uint8_t>& data, std::uint64_t n) {
    append_u32(data, std::uint32_t(n)); append_u32(data, std::uint32_t(n >> 32));
}
void append_integer(std::vector<std::uint8_t>& data, const UInt384& n) {
    for (int i = 0; i < WORDS; ++i) append_u32(data, n.w[i]);
}
void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}
bool canonical_field(const UInt384& value, const Job& job) {
    return job.kind ? bit_length(value) <= int(job.field_bits)
                    : compare(value, job.modulus) < 0;
}
void validate_point(const Point& point, const Job& job,
                    const std::string& name) {
    require(point.infinity <= 1, name + ": invalid infinity flag");
    require(canonical_field(point.x, job) && canonical_field(point.y, job),
            name + ": noncanonical coordinates");
    if (point.infinity)
        require(is_zero(point.x) && is_zero(point.y),
                name + ": infinity must have zero coordinates");
    require(on_curve(point, job), name + ": point is not on the curve");
}
Job load_job(const std::string& path, JobExt& ext) {
    const auto bytes = read_file(path, JOB4_BYTES);
    require(bytes.size() == JOB_BYTES || bytes.size() == JOB4_BYTES,
            "job must contain exactly 6568 or 6776 bytes");
    const bool fast_walk = bytes.size() == JOB4_BYTES;
    const bool negation_walk = bytes.size() == JOB_BYTES
        && std::memcmp(bytes.data(), "ECCJOB04", 8) == 0;
    require(std::memcmp(bytes.data(), (fast_walk || negation_walk) ? "ECCJOB04" : "ECCJOB03", 8) == 0,
            "invalid job magic");
    Reader r{bytes, 8}; Job job{};
    job.kind = r.u32(); job.field_bits = r.u32(); job.scalar_bits = r.u32();
    job.dp_bits = r.u32(); job.lanes = r.u32(); job.steps_per_round = r.u32();
    job.table_size = r.u32(); job.reserved = r.u32();
    require(job.kind <= 1, "unsupported field kind");
    require(job.field_bits >= 2 && job.field_bits <= 359,
            "field_bits must be between 2 and 359");
    require(job.scalar_bits >= 2 && job.scalar_bits <= 360,
            "scalar_bits must be between 2 and 360");
    require(job.dp_bits >= 1 && job.dp_bits <= 40, "dp_bits must be 1..40");
    require(job.lanes >= 1 && job.lanes <= MAX_LANES, "lanes must be 1..4096");
    require(job.steps_per_round >= 1 && job.steps_per_round <= MAX_ROUND_STEPS,
            "steps_per_round must be 1..1048576");
    require(job.table_size == 32 && job.reserved == (negation_walk ? 1U : 0U),
            "unsupported table size or reserved field");
    job.modulus = r.integer(); job.a = r.integer(); job.b = r.integer();
    job.n = r.integer(); job.gx = r.integer(); job.gy = r.integer();
    job.qx = r.integer(); job.qy = r.integer();
    require(bit_length(job.modulus) == int(job.field_bits) + int(job.kind),
            "modulus has the wrong bit length");
    require((job.modulus.w[0] & 1U) != 0, "modulus must be odd");
    require(bit_length(job.n) == int(job.scalar_bits), "order has wrong bit length");
    require(compare(job.n, small(2)) >= 0, "order must be at least two");
    require(canonical_field(job.a, job) && canonical_field(job.b, job),
            "noncanonical curve coefficients");
    if (job.kind) {
        require(!is_zero(job.b), "binary curve must have nonzero b");
    } else {
        const UInt384 a2 = field_multiply(job.a, job.a, job);
        const UInt384 a3 = field_multiply(a2, job.a, job);
        const UInt384 b2 = field_multiply(job.b, job.b, job);
        // Repeated addition also permits fields smaller than the constants.
        UInt384 four_a3{}, twentyseven_b2{};
        for (int i = 0; i < 4; ++i)
            four_a3 = field_add(four_a3, a3, job);
        for (int i = 0; i < 27; ++i)
            twentyseven_b2 = field_add(twentyseven_b2, b2, job);
        require(!is_zero(field_add(four_a3, twentyseven_b2, job)),
                "singular prime curve");
    }
    validate_point(Point{job.gx, job.gy, 0}, job, "G");
    validate_point(Point{job.qx, job.qy, 0}, job, "Q");
    for (int i = 0; i < 32; ++i) {
        Jump& j = job.jumps[i];
        j.x = r.integer(); j.y = r.integer(); j.da = r.integer(); j.db = r.integer();
        require(compare(j.da, job.n) < 0 && compare(j.db, job.n) < 0,
                "jump coefficients must be reduced");
        validate_point(Point{j.x, j.y, 0}, job, "jump " + std::to_string(i));
    }
    if (fast_walk) {
        ext.walk = r.u32(); ext.table_log2 = r.u32(); ext.anchor_log2 = r.u32();
        ext.dp_shift = r.u32();
        ext.escape.x = r.integer(); ext.escape.y = r.integer();
        ext.escape.da = r.integer(); ext.escape.db = r.integer();
        require(job.reserved == 0, "fast walk reserved field must be zero");
        require(ext.walk == f131::WALK_V3 || ext.walk == f131::WALK_V4,
                "unsupported walk");
        require(ext.table_log2 == 5, "unsupported partition table size");
        require(ext.anchor_log2 >= 2 && ext.anchor_log2 <= 24, "invalid cycle anchor period");
        require(ext.dp_shift >= 1 && ext.dp_shift <= 128 - job.dp_bits, "invalid DP bit window");
        require(compare(ext.escape.da, job.n) < 0 && compare(ext.escape.db, job.n) < 0,
                "escape coefficients must be reduced");
        validate_point(Point{ext.escape.x, ext.escape.y, 0}, job, "escape jump");
        require(f131::fast_curve(job.kind, job.field_bits, job.modulus),
                "walks 3 and 4 need a 131-bit Certicom field");
    } else if (negation_walk) {
        ext.walk = f131::WALK_V2;  // dispatch to walk_lane_any via job.reserved
    }
    require(r.pos == bytes.size(), "job parser length mismatch");
    return job;
}
std::vector<State> load_states(const std::string& path, const Job& job) {
    const std::size_t wanted = std::size_t(job.lanes) * STATE_BYTES;
    const auto bytes = read_file(path, wanted);
    require(bytes.size() == wanted, "input state length does not match lane count");
    Reader r{bytes}; std::vector<State> states(job.lanes);
    for (std::uint32_t i = 0; i < job.lanes; ++i) {
        State& s = states[i];
        s.x = r.integer(); s.y = r.integer(); s.a = r.integer(); s.b = r.integer();
        s.trail_id = r.u64(); s.steps = r.u64();
        s.active = r.u32(); s.infinity = r.u32();
        require(s.active <= 1, "invalid active flag in state " + std::to_string(i));
        require(compare(s.a, job.n) < 0 && compare(s.b, job.n) < 0,
                "noncanonical scalar in state " + std::to_string(i));
        validate_point(Point{s.x, s.y, s.infinity}, job,
                       "state " + std::to_string(i));
        if (job.reserved && !s.infinity)
            require(is_class_representative(s.x, s.y, job),
                    "state " + std::to_string(i) +
                    ": not the canonical class representative");
    }
    return states;
}
void append_state(std::vector<std::uint8_t>& data, const State& s) {
    append_integer(data, s.x); append_integer(data, s.y);
    append_integer(data, s.a); append_integer(data, s.b);
    append_u64(data, s.trail_id); append_u64(data, s.steps);
    append_u32(data, s.active); append_u32(data, s.infinity);
}
void write_file(const std::string& path, const std::vector<std::uint8_t>& bytes) {
    std::ofstream output(path, std::ios::binary | std::ios::trunc);
    if (!output) throw std::runtime_error("cannot open output file: " + path);
    if (!bytes.empty())
        output.write(reinterpret_cast<const char*>(bytes.data()), bytes.size());
    output.close();
    if (!output) throw std::runtime_error("failed writing output file: " + path);
}
#ifdef __CUDACC__
void cuda_check(cudaError_t error, const char* action) {
    if (error != cudaSuccess)
        throw std::runtime_error(std::string(action) + ": " + cudaGetErrorString(error));
}
template<typename T> struct DeviceBuffer {
    T* ptr = nullptr;
    explicit DeviceBuffer(std::size_t count) {
        cuda_check(cudaMalloc(reinterpret_cast<void**>(&ptr), count * sizeof(T)),
                   "cudaMalloc");
    }
    ~DeviceBuffer() { if (ptr) cudaFree(ptr); }
    DeviceBuffer(const DeviceBuffer&) = delete;
    DeviceBuffer& operator=(const DeviceBuffer&) = delete;
};
// Best-effort stack limit raise: on memory-tight shared GPUs the driver's
// per-thread stack reservation can fail with OOM even when plenty of device
// memory is free. Fall back through smaller limits and finally keep the
// current one; the kernel launch itself will report a real stack shortfall.
inline void cuda_raise_stack_limit(std::size_t wanted) {
    for (std::size_t size : {wanted, wanted / 2, wanted / 4}) {
        if (size == 0) break;
        if (cudaDeviceSetLimit(cudaLimitStackSize, size) == cudaSuccess) return;
        cudaGetLastError(); // clear the error for the next attempt
    }
    std::size_t current = 0;
    cudaDeviceGetLimit(&current, cudaLimitStackSize);
    std::cerr << "engine: CUDA stack limit raise to " << wanted
              << " failed; keeping " << current << '\n';
}

void run_cuda(const Job& job, std::vector<State>& states,
              std::vector<int>& errors) {
    int count = 0;
    cuda_check(cudaGetDeviceCount(&count), "CUDA device discovery");
    require(count > 0, "no CUDA device is available");
    cuda_raise_stack_limit(8192);
    DeviceBuffer<Job> device_job(1);
    DeviceBuffer<State> device_states(job.lanes);
    DeviceBuffer<int> device_errors(job.lanes);
    cuda_check(cudaMemcpy(device_job.ptr, &job, sizeof(job), cudaMemcpyHostToDevice),
               "copy job to CUDA");
    cuda_check(cudaMemcpy(device_states.ptr, states.data(),
                          sizeof(State) * job.lanes, cudaMemcpyHostToDevice),
               "copy states to CUDA");
#ifdef ECC_PROFILE_CUDA
    cudaEvent_t kernel_start{}, kernel_stop{};
    cuda_check(cudaEventCreate(&kernel_start), "create CUDA start event");
    cuda_check(cudaEventCreate(&kernel_stop), "create CUDA stop event");
    cuda_check(cudaEventRecord(kernel_start), "record CUDA start event");
#endif
    if (job.reserved) {
        walk_kernel<<<(job.lanes + 127) / 128, 128>>>(
            device_job.ptr, device_states.ptr, device_errors.ptr);
    } else {
        walk_kernel_v2<<<(job.lanes + 127) / 128, 128>>>(
            device_job.ptr, device_states.ptr, device_errors.ptr);
    }
    cuda_check(cudaGetLastError(), "CUDA walk launch");
#ifdef ECC_PROFILE_CUDA
    cuda_check(cudaEventRecord(kernel_stop), "record CUDA stop event");
    cuda_check(cudaEventSynchronize(kernel_stop), "synchronize CUDA stop event");
    float kernel_ms = 0.0f;
    cuda_check(cudaEventElapsedTime(&kernel_ms, kernel_start, kernel_stop),
               "CUDA kernel elapsed time");
    std::cerr << "ECC_PROFILE_CUDA_KERNEL_MS=" << kernel_ms << '\n';
    cuda_check(cudaEventDestroy(kernel_start), "destroy CUDA start event");
    cuda_check(cudaEventDestroy(kernel_stop), "destroy CUDA stop event");
#endif
    cuda_check(cudaDeviceSynchronize(), "CUDA walk execution");
    cuda_check(cudaMemcpy(states.data(), device_states.ptr,
                          sizeof(State) * job.lanes, cudaMemcpyDeviceToHost),
               "copy states from CUDA");
    cuda_check(cudaMemcpy(errors.data(), device_errors.ptr,
                          sizeof(int) * job.lanes, cudaMemcpyDeviceToHost),
               "copy errors from CUDA");
}
template <class FD>
void run_cuda_fast_field(const Job& job, const JobExt& ext, std::vector<State>& states,
                         std::vector<int>& errors) {
    f131::Prepared<FD> walk = f131::prepare<FD>(job, ext.walk, ext.anchor_log2, ext.dp_shift, ext.escape);
    std::vector<f131::Lane<FD>> lanes(job.lanes);
    for (std::uint32_t i = 0; i < job.lanes; ++i) lanes[i] = f131::lane_in(states[i], walk);
    int count = 0;
    cuda_check(cudaGetDeviceCount(&count), "CUDA device discovery");
    require(count > 0, "no CUDA device is available");
    // Lanes per thread: the compiled instantiations are 4, 8 and 16; the
    // default is the smallest, so behaviour only changes when an operator
    // asks for more. A larger K needs more per-thread stack for the lane
    // array and the prefix-product chain.
    int k = 4;
    if (const char* value = std::getenv("ECC_FAST_LANES")) {
        const int requested = std::atoi(value);
        if (requested == 8 || requested == 16) k = requested;
    }
    cuda_raise_stack_limit(k >= 16 ? 32768 : 8192);
    DeviceBuffer<typename FD::C> device_ctx(1);
    DeviceBuffer<f131::Entry<FD>> device_table(walk.table.size());
    DeviceBuffer<f131::Params> device_params(1);
    DeviceBuffer<f131::Lane<FD>> device_lanes(job.lanes);
    cuda_check(cudaMemcpy(device_ctx.ptr, &walk.ctx, sizeof(walk.ctx), cudaMemcpyHostToDevice),
               "copy context to CUDA");
    cuda_check(cudaMemcpy(device_table.ptr, walk.table.data(),
                          walk.table.size() * sizeof(walk.table[0]), cudaMemcpyHostToDevice),
               "copy jump table to CUDA");
    cuda_check(cudaMemcpy(device_params.ptr, &walk.params, sizeof(walk.params),
                          cudaMemcpyHostToDevice), "copy parameters to CUDA");
    cuda_check(cudaMemcpy(device_lanes.ptr, lanes.data(), lanes.size() * sizeof(lanes[0]),
                          cudaMemcpyHostToDevice), "copy lanes to CUDA");
    const std::uint32_t threads = (job.lanes + k - 1) / k;
    // Launches are stream-ordered; a long round is split only so that one
    // kernel never runs long enough to trip a display watchdog.
    for (std::uint32_t done = 0; done < job.steps_per_round;) {
        const std::uint32_t steps = std::min<std::uint32_t>(1024, job.steps_per_round - done);
        if (k == 16)
            fast_kernel<FD, 16><<<(threads + 127) / 128, 128>>>(
                device_ctx.ptr, device_table.ptr, device_params.ptr, device_lanes.ptr,
                job.lanes, steps);
        else if (k == 8)
            fast_kernel<FD, 8><<<(threads + 127) / 128, 128>>>(
                device_ctx.ptr, device_table.ptr, device_params.ptr, device_lanes.ptr,
                job.lanes, steps);
        else
            fast_kernel<FD, 4><<<(threads + 127) / 128, 128>>>(
                device_ctx.ptr, device_table.ptr, device_params.ptr, device_lanes.ptr,
                job.lanes, steps);
        cuda_check(cudaGetLastError(), "CUDA fast walk launch");
        done += steps;
    }
    cuda_check(cudaDeviceSynchronize(), "CUDA fast walk execution");
    cuda_check(cudaMemcpy(lanes.data(), device_lanes.ptr, lanes.size() * sizeof(lanes[0]),
                          cudaMemcpyDeviceToHost), "copy lanes from CUDA");
    for (std::uint32_t i = 0; i < job.lanes; ++i) {
        f131::lane_out(lanes[i], walk, states[i]);
        errors[i] = int(lanes[i].err);
    }
}
// False when the curve has no specialised arithmetic.
bool run_cuda_fast(const Job& job, const JobExt& ext, std::vector<State>& states,
                   std::vector<int>& errors) {
    if (!f131::fast_curve(job.kind, job.field_bits, job.modulus)) return false;
    if (job.kind)
        run_cuda_fast_field<f131::BinaryField<true>>(job, ext, states, errors);
    else if (job.field_bits <= 131)
        run_cuda_fast_field<f131::PrimeField<std::uint32_t, 5>>(job, ext, states, errors);
    else
        run_cuda_fast_field<f131::PrimeField<std::uint64_t, 6>>(job, ext, states, errors);
    return true;
}
#endif

void check_sha256(const std::uint8_t* input, unsigned length,
                  const std::string& expected) {
    std::uint8_t digest[32]{};
    require(sha256_short(input, length, digest), "SHA-256 input bound");
    const char hex[] = "0123456789abcdef";
    std::string actual;
    for (unsigned i = 0; i < 32; ++i) {
        actual += hex[digest[i] >> 4];
        actual += hex[digest[i] & 15];
    }
    require(actual == expected, "SHA-256 known-answer mismatch");
}

void sha256_self_test() {
    const std::uint8_t abc[] = {'a', 'b', 'c'};
    check_sha256(nullptr, 0,
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    check_sha256(abc, 3,
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    std::uint8_t sequential[91]{};
    for (unsigned i = 0; i < 91; ++i) sequential[i] = std::uint8_t(i);
    check_sha256(sequential, 55,
        "463eb28e72f82e0a96c0a4cc53690c571281131f672aa229e0d45ae59b598b59");
    check_sha256(sequential, 56,
        "da2ae4d6b36748f2a318f23e7ab1dfdf45acdc9d049bd80e59de82a60895f562");
    check_sha256(sequential, 64,
        "fdeab9acf3710362bd2658cdc9a29e8f9c757fcf9811603a8c447cd1d9151108");
    check_sha256(sequential, 90,
        "e052dff9e1c94aaa49556f86fad55029a4875839fda57f5005f4c4403876b256");
    std::uint8_t digest[32]{};
    require(!sha256_short(sequential, 91, digest), "SHA-256 oversized input");
    require(!sha256_short(nullptr, 1, digest), "SHA-256 null input");
    // Cross-byte tail masking, including exactly 40 trailing bits.
    digest[0] = 31;
    require(digest_distinguished(digest, 40), "SHA-256 tail ignores prefix");
    digest[27] = 1;
    require(digest_distinguished(digest, 32), "SHA-256 32-bit tail");
    require(!digest_distinguished(digest, 33), "SHA-256 33-bit tail");
    digest[27] = 0x80;
    require(digest_distinguished(digest, 39), "SHA-256 39-bit tail");
    require(!digest_distinguished(digest, 40), "SHA-256 40-bit tail");
}

// ---------------------------------------------------------------------------
// Known-answer ECDLP solve: build a small job in memory, run the shipped walk
// against a distinguished-point table until a collision, and require the
// recovered scalar to equal the planted one. Instances below were produced by
// rust/ecc_accel challenge_gen (gen-pr27-5ffc2a, gen-bi27-ee52ce); both pass
// the repository's Python Instance.validate().
// ---------------------------------------------------------------------------

inline UInt384 small64(std::uint64_t n) {
    UInt384 r{};
    r.w[0] = std::uint32_t(n);
    r.w[1] = std::uint32_t(n >> 32);
    return r;
}

struct KatInstance {
    bool binary;
    std::uint32_t bits;
    std::uint64_t modulus, a, b, n, gx, gy, qx, qy, d;
};

const KatInstance KAT_PRIME{false, 27, 0x5fcc449ULL, 0x3ac80dbULL, 0x1e01277ULL,
                            0xdaf759ULL, 0x5b9ea98ULL, 0x3074cdbULL,
                            0x42cccb0ULL, 0x17ff326ULL, 0x8614c6ULL};
const KatInstance KAT_BINARY{true, 27, 0xcee2d25ULL, 0x30ac26cULL, 0x5463b0bULL,
                             0x200079dULL, 0x49aa1f8ULL, 0x6b85ad9ULL,
                             0x3abb676ULL, 0x7637db5ULL, 0x1032527ULL};

Point kat_mul(const Job& job, const Point& p, const UInt384& k) {
    Point r = identity();
    for (int i = bit_length(k) - 1; i >= 0; --i) {
        Point t{};
        require(point_add(r, r, job, t), "kat doubling");
        r = t;
        if (bit(k, i)) {
            require(point_add(r, p, job, t), "kat addition");
            r = t;
        }
    }
    return r;
}

void kat_solve(const KatInstance& kat, bool negation) {
    Job job{};
    job.kind = kat.binary ? 1 : 0;
    job.field_bits = kat.bits;
    job.dp_bits = 6;
    {
        unsigned bits = 0;
        for (std::uint64_t v = kat.n; v; v >>= 1) ++bits;
        job.scalar_bits = bits;
    }
    job.lanes = 32;
    job.steps_per_round = 256;
    job.table_size = 32;
    job.reserved = negation ? 1 : 0;
    job.modulus = small64(kat.modulus);
    job.a = small64(kat.a);
    job.b = small64(kat.b);
    job.n = small64(kat.n);
    job.gx = small64(kat.gx); job.gy = small64(kat.gy);
    job.qx = small64(kat.qx); job.qy = small64(kat.qy);
    const Point G{job.gx, job.gy, 0}, Q{job.qx, job.qy, 0};
    require(on_curve(G, job) && on_curve(Q, job), "kat base points on curve");
    // Jumps: jump_i = c_i*G with da = c_i, db = 0, c_i = 32i + 17 (all finite,
    // since 32*31 + 17 = 1009 << n). This mirrors how packed jobs carry
    // nonzero G multiples with known coefficients.
    for (unsigned i = 0; i < 32; ++i) {
        const UInt384 c = small(32 * i + 17);
        const Point jp = kat_mul(job, G, c);
        require(!jp.infinity, "kat jump finite");
        job.jumps[i].x = jp.x; job.jumps[i].y = jp.y;
        job.jumps[i].da = c; job.jumps[i].db = UInt384{};
    }
    // Sanity: Q == d*G as planted.
    require(point_equal(kat_mul(job, G, small64(kat.d)), Q), "kat planted d");

    struct Entry { UInt384 a, b; };
    std::unordered_map<std::string, Entry> table;
    std::vector<State> lanes(job.lanes);
    std::uint64_t seed = 0x9e3779b97f4a7c15ULL;
    auto next_rand = [&]() {
        std::uint64_t z = (seed += 0x9e3779b97f4a7c15ULL);
        z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
        z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
        return z ^ (z >> 31);
    };
    auto fresh = [&](std::uint64_t trail) {
        State s{};
        for (;;) {
            UInt384 a{}, b{};
            a.w[0] = std::uint32_t(next_rand() % kat.n);
            b.w[0] = std::uint32_t(next_rand() % kat.n);
            if (is_zero(b)) continue;
            Point r = kat_mul(job, G, a);
            Point t = kat_mul(job, Q, b);
            Point sum{};
            require(point_add(r, t, job, sum), "kat trail start");
            if (sum.infinity) continue;
            if (negation && compare(sum.y, negated_y(sum.x, sum.y, job)) > 0) {
                sum.y = negated_y(sum.x, sum.y, job);
                a = negate_scalar(a, job);
                b = negate_scalar(b, job);
            }
            s.x = sum.x; s.y = sum.y; s.infinity = 0; s.active = 1;
            s.a = a; s.b = b; s.trail_id = trail; s.steps = 0;
            return s;
        }
    };
    std::uint64_t trail = 0;
    for (auto& s : lanes) s = fresh(trail++);
    const std::uint64_t cap = 32ULL << job.dp_bits;
    UInt384 recovered{};
    bool solved = false;
    for (std::uint64_t rounds = 0; rounds < 4096 && !solved; ++rounds) {
        for (auto& s : lanes) {
            if (!s.active) continue;
            require(walk_lane_any(job, s, job.steps_per_round) == 0, "kat walk");
        }
        for (auto& s : lanes) {
            if (s.active) {
                if (s.steps >= cap) s = fresh(trail++);
                continue;
            }
            if (s.infinity) { s = fresh(trail++); continue; }
            std::string key(reinterpret_cast<const char*>(&s.x), sizeof(UInt384));
            key.append(reinterpret_cast<const char*>(&s.y), sizeof(UInt384));
            auto found = table.find(key);
            if (found == table.end()) {
                table.emplace(key, Entry{s.a, s.b});
            } else if (!equal(found->second.a, s.a) || !equal(found->second.b, s.b)) {
                const UInt384 denom = subtract_mod(s.b, found->second.b, job.n);
                if (!is_zero(denom)) {
                    UInt384 inv{};
                    if (inverse_mod(denom, job.n, inv)) {
                        recovered = multiply_mod(
                            subtract_mod(found->second.a, s.a, job.n), inv, job.n);
                        solved = true;
                    }
                }
            }
            if (solved) break;
            s = fresh(trail++);
        }
    }
    require(solved, "kat walk found no collision");
    require(equal(recovered, small64(kat.d)), "kat recovered scalar mismatch");
}

void self_test() {
    sha256_self_test();
    const UInt384 prime = small(101);
    UInt384 inv{};
    require(!inverse_mod(small(0), prime, inv), "inverse zero must fail");
    for (std::uint32_t a = 0; a < 101; ++a) {
        for (std::uint32_t b = 0; b < 101; ++b)
            require(equal(multiply_mod(small(a), small(b), prime),
                          small((a * b) % 101)), "prime multiplication");
        if (a) {
            require(inverse_mod(small(a), prime, inv), "prime inverse exists");
            require(is_one(multiply_mod(small(a), inv, prime)), "prime inverse");
        }
    }
    // Exercise carries and the odd-half path above 64 bits using 2^127 - 1.
    UInt384 mersenne{};
    mersenne.w[0] = mersenne.w[1] = mersenne.w[2] = 0xffffffffU;
    mersenne.w[3] = 0x7fffffffU;
    const UInt384 minus_one = subtract_raw(mersenne, small(1));
    require(is_one(multiply_mod(minus_one, minus_one, mersenne)),
            "wide modular multiplication");
    for (std::uint32_t a = 2; a <= 64; ++a) {
        const UInt384 value = subtract_raw(mersenne, small(a));
        require(inverse_mod(value, mersenne, inv), "wide inverse exists");
        require(is_one(multiply_mod(value, inv, mersenne)), "wide inverse");
    }
    Job binary{}; binary.kind = 1; binary.field_bits = 4;
    binary.modulus = small(0x13); binary.a = small(1); binary.b = small(1);
    require(!binary_inverse(small(0), binary, inv), "binary inverse zero");
    for (std::uint32_t a = 0; a < 16; ++a) {
        for (std::uint32_t b = 0; b < 16; ++b) {
            std::uint32_t expected = 0;
            for (int i = 0; i < 4; ++i) if ((b >> i) & 1U) expected ^= a << i;
            for (int i = 6; i >= 4; --i)
                if ((expected >> i) & 1U) expected ^= 0x13U << (i - 4);
            require(equal(binary_multiply(small(a), small(b), binary),
                          small(expected)), "binary multiplication");
        }
        if (a) {
            require(binary_inverse(small(a), binary, inv), "binary inverse exists");
            require(is_one(binary_multiply(small(a), inv, binary)), "binary inverse");
        }
    }
    // Match the full-width shift and polynomial fold at every word boundary.
    for (int degree = 2; degree <= 359; ++degree) {
        Job check{};
        check.kind = 1;
        check.field_bits = std::uint32_t(degree);
        check.modulus = small(3);
        check.modulus.w[degree / 32] |= 1U << (degree % 32);
        for (int pattern = 0; pattern < 4; ++pattern) {
            UInt384 value{};
            for (int i = 0; i < (degree + 31) / 32; ++i)
                value.w[i] = (pattern & 1) ? 0xffffffffU
                    : std::uint32_t(0x9e3779b9U * std::uint32_t(i + degree + pattern));
            value.w[(degree - 1) / 32] &=
                0xffffffffU >> (31 - ((degree - 1) % 32));
            if (pattern & 2)
                value.w[(degree - 1) / 32] |= 1U << ((degree - 1) % 32);
            UInt384 expected = shift_left(value, 1);
            if (bit(value, degree - 1))
                expected = xor_value(expected, check.modulus);
            require(equal(binary_xtime(value, check), expected),
                    "binary xtime reference mismatch");
        }
    }
    Job curve{}; curve.modulus = small(17); curve.field_bits = 5;
    curve.a = small(2); curve.b = small(2);
    const Point g{small(5), small(1), 0};
    Point doubled{};
    require(point_add(g, g, curve, doubled), "prime double succeeds");
    require(point_equal(doubled, Point{small(6), small(3), 0}),
            "known prime doubling vector");
    Point sum = identity();
    for (int i = 1; i <= 19; ++i) {
        Point next{};
        require(point_add(sum, g, curve, next), "prime order walk");
        sum = next;
        require(on_curve(sum, curve), "prime group closure");
        require(bool(sum.infinity) == (i == 19), "known prime order");
    }
    std::vector<Point> points{identity()};
    for (std::uint32_t x = 0; x < 16; ++x)
        for (std::uint32_t y = 0; y < 16; ++y) {
            const Point p{small(x), small(y), 0};
            if (on_curve(p, binary)) points.push_back(p);
        }
    require(points.size() > 4, "binary point enumeration");
    for (const Point& p : points) {
        Point negative = p;
        if (!p.infinity) negative.y = xor_value(p.x, p.y);
        Point result{};
        require(point_add(p, negative, binary, result) && result.infinity,
                "binary inverse point");
        for (const Point& q : points) {
            Point pq{}, qp{};
            require(point_add(p, q, binary, pq) && point_add(q, p, binary, qp),
                    "binary addition succeeds");
            require(on_curve(pq, binary) && point_equal(pq, qp),
                    "binary closure and commutativity");
            for (const Point& r : points) {
                Point left{}, qr{}, right{};
                require(point_add(pq, r, binary, left) &&
                        point_add(q, r, binary, qr) &&
                        point_add(p, qr, binary, right) &&
                        point_equal(left, right), "binary associativity");
            }
        }
    }
    // Negation classes: exactly one of P and -P is the representative.
    for (int field = 0; field < 2; ++field) {
        const Job& group = field ? binary : curve;
        for (std::uint32_t x = 0; x < 17; ++x)
            for (std::uint32_t y = 0; y < 17; ++y) {
                const Point p{small(x), small(y), 0};
                if (!on_curve(p, group)) continue;
                Point n = p;
                n.y = negated_y(p.x, p.y, group);
                require(on_curve(n, group), "negative stays on the curve");
                require(equal(negated_y(n.x, n.y, group), p.y),
                        "negation is an involution");
                const bool self_inverse = equal(p.y, n.y);
                require(self_inverse ||
                        is_class_representative(p.x, p.y, group) !=
                        is_class_representative(n.x, n.y, group),
                        "exactly one representative per negation class");
            }
    }
    kat_solve(KAT_PRIME, false);
    kat_solve(KAT_BINARY, false);
    kat_solve(KAT_BINARY, true);
    std::cout << "{\"self_test\":\"passed\",\"wide_modulus_bits\":127,"
                 "\"prime_control_order\":19,\"binary_field_bits\":4,"
                 "\"kat_solves\":3}\n";
}

unsigned cpu_threads() {
#ifdef _OPENMP
    return unsigned(std::max(1, omp_get_max_threads()));
#else
    // Builds without OpenMP (Apple Clang, plain MSVC) honor the same knob, so
    // the client's lane sizing and container CPU limits behave identically.
    const char* value = std::getenv("OMP_NUM_THREADS");
    unsigned parsed = 0;
    for (; value && *value >= '0' && *value <= '9' && parsed < 100000; ++value)
        parsed = parsed * 10 + unsigned(*value - '0');
    if (parsed) return parsed;
    return std::max(1U, std::thread::hardware_concurrency());
#endif
}

// Lanes are independent, so spreading them over cores gives output identical
// to the serial loop. OpenMP is used when the compiler provides it.
void run_cpu(const Job& job, std::vector<State>& states,
             std::vector<int>& errors) {
    const int lanes = int(job.lanes);
#ifdef _OPENMP
#pragma omp parallel for schedule(dynamic, 1)
    for (int i = 0; i < lanes; ++i)
        errors[i] = walk_lane_any(job, states[i], job.steps_per_round);
#else
    std::atomic<int> next{0};
    auto worker = [&]() {
        for (int i = next++; i < lanes; i = next++)
            errors[i] = walk_lane_any(job, states[i], job.steps_per_round);
    };
    const unsigned wanted = std::min(cpu_threads(), unsigned(lanes));
    std::vector<std::thread> pool;
    try {
        for (unsigned t = 1; t < wanted; ++t) pool.emplace_back(worker);
    } catch (const std::system_error&) {
        // Fewer threads only changes the schedule, never the output.
    }
    worker();
    for (std::thread& thread : pool) thread.join();
#endif
}

std::string json_string(const std::string& value) {
    std::string out = "\"";
    for (const char c : value) {
        if (c == '"' || c == '\\') out += '\\';
        if (static_cast<unsigned char>(c) >= 0x20) out += c;
    }
    return out + "\"";
}

// Reports the compiled backends and visible devices so a client can choose a
// backend without starting a round.
void probe() {
    std::vector<std::string> backends{"cpu"};
    std::cout << "{\"cpu_threads\":" << cpu_threads();
#ifdef _OPENMP
    std::cout << ",\"openmp\":true";
#else
    std::cout << ",\"openmp\":false";
#endif
#ifdef __CUDACC__
    backends.push_back("cuda");
    int count = 0;
    if (cudaGetDeviceCount(&count) != cudaSuccess) count = 0;
    std::cout << ",\"cuda_devices\":" << count;
#endif
#ifdef ECC_METAL
    backends.push_back("metal");
    std::cout << ",\"metal_devices\":[";
    const std::vector<std::string> devices = metal_devices();
    for (std::size_t i = 0; i < devices.size(); ++i)
        std::cout << (i ? "," : "") << json_string(devices[i]);
    std::cout << "]";
#endif
    std::cout << ",\"backends\":[";
    for (std::size_t i = 0; i < backends.size(); ++i)
        std::cout << (i ? "," : "") << json_string(backends[i]);
    std::cout << "]}\n";
}

// Specialised CPU arithmetic is on unless ECC_ENGINE_FAST=0, which forces the
// reference engine (the baseline of benchmarks/rho131 and the correctness
// oracle for the specialised paths).
bool fast_enabled() {
    const char* value = std::getenv("ECC_ENGINE_FAST");
    return !(value && std::string(value) == "0");
}

double process_cpu_seconds() {
#ifdef _WIN32
    // MSVC's clock() measures wall time; sum kernel and user CPU time instead.
    FILETIME created, exited, kernel, user;
    require(GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user) != 0,
            "cannot read process CPU time");
    const auto ticks = [](FILETIME t) {
        return (std::uint64_t(t.dwHighDateTime) << 32) | t.dwLowDateTime;
    };
    return double(ticks(kernel) + ticks(user)) / 10000000.0;
#else
    const std::clock_t value = std::clock();
    require(value != std::clock_t(-1), "cannot read process CPU time");
    return double(value) / CLOCKS_PER_SEC;
#endif
}

// One round: reads INPUT, advances every lane, writes OUTPUT and DPS and
// returns the JSON receipt.
std::string execute_round(const std::string& backend, Job job, const JobExt& ext,
                          const std::string& input, const std::string& output,
                          const std::string& dps_path) {
    require(input != output && output != dps_path && input != dps_path,
            "output state and DP paths must differ");
    const double cpu_start = process_cpu_seconds();
    std::vector<State> states = load_states(input, job);
    std::vector<std::uint32_t> was_active(job.lanes);
    for (std::uint32_t i = 0; i < job.lanes; ++i) was_active[i] = states[i].active;
    std::vector<int> errors(job.lanes, 0);
    bool done = false;
    bool metal_soft_mul32 = false;
    const char* engine = "reference";
    require(backend != "metal" || job.reserved == 0,
            "generic negation walk is not implemented for Metal");
    if (job.reserved == 0 && backend == "cpu" && (fast_enabled() || ext.walk != f131::WALK_V2)) {
        done = f131::run_cpu_fast_job(job, ext.walk, ext.anchor_log2, ext.dp_shift, ext.escape, states,
                                      errors, cpu_threads());
        if (done) engine = "fast131";
    }
#ifdef __CUDACC__
    if (!done && job.reserved == 0 && backend == "cuda" && (fast_enabled() || ext.walk != f131::WALK_V2)) {
        done = run_cuda_fast(job, ext, states, errors);
        if (done) engine = "fast131";
    }
#endif
#ifdef ECC_METAL
    if (!done && job.reserved == 0 && backend == "metal" && (fast_enabled() || ext.walk != f131::WALK_V2)) {
        done = run_metal_fast(job, ext, states, errors, metal_soft_mul32);
        if (done) engine = "fast131";
    }
#endif
    require(done || job.reserved != 0 || ext.walk == f131::WALK_V2,
            "walks 3 and 4 need a specialised engine backend");
    if (!done) {
        if (backend == "cpu") run_cpu(job, states, errors);
#ifdef __CUDACC__
        else if (backend == "cuda") run_cuda(job, states, errors);
#endif
#ifdef ECC_METAL
        else if (backend == "metal") run_metal(job, states, errors);
#endif
    }
    for (std::uint32_t i = 0; i < job.lanes; ++i)
        require(errors[i] == 0, "lane " + std::to_string(i) +
                (errors[i] == 2 ? ": step counter exhausted" :
                                  (errors[i] == 3 ? ": point digest failed" :
                                   ": field inversion failed or watchdog expired")));
    std::vector<std::uint8_t> out, dps;
    out.reserve(std::size_t(job.lanes) * STATE_BYTES);
    for (std::uint32_t i = 0; i < job.lanes; ++i) {
        append_state(out, states[i]);
        if (was_active[i] && !states[i].active && !states[i].infinity)
            append_state(dps, states[i]);
    }
    write_file(output, out); write_file(dps_path, dps);
    // Process CPU time of the round, summed over threads: lets a benchmark on
    // a shared host report steps per CPU-second instead of per wall second.
    const double cpu = process_cpu_seconds() - cpu_start;
    require(cpu >= 0, "process CPU clock moved backwards");
    return "{\"backend\":\"" + backend + "\",\"engine\":\"" + engine +
           "\",\"metal_soft_mul32\":" + (metal_soft_mul32 ? "true" : "false") +
           ",\"cpu_seconds\":" + std::to_string(cpu) + ",\"lanes\":" +
           std::to_string(job.lanes) + ",\"distinguished_points\":" +
           std::to_string(dps.size() / STATE_BYTES) + "}";
}

std::vector<std::string> split_tabs(const std::string& line) {
    std::vector<std::string> parts;
    std::size_t start = 0;
    for (;;) {
        const std::size_t tab = line.find('\t', start);
        parts.push_back(line.substr(start, tab == std::string::npos ? tab : tab - start));
        if (tab == std::string::npos) return parts;
        start = tab + 1;
    }
}

int run(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--self-test") {
        self_test(); f131::self_test(); return 0;
    }
    if (argc == 2 && std::string(argv[1]) == "--probe") {
        probe(); return 0;
    }
#ifdef ECC_METAL
    if (argc == 2 && std::string(argv[1]) == "--emit-metal-source") {
        std::cout << metal_source(); return 0;
    }
    if (argc == 2 && std::string(argv[1]) == "--emit-metal-fast-source") {
        std::cout << fast_metal_source(); return 0;
    }
    if (argc == 2 && std::string(argv[1]) == "--emit-metal-soft32-source") {
        std::cout << fast_metal_source(true); return 0;
    }
#endif
    const bool serve = argc == 4 && std::string(argv[1]) == "--serve";
    require(serve || (argc == 7 && std::string(argv[1]) == "--backend"),
            "usage: engine --backend cpu|cuda|metal JOB INPUT_STATES OUTPUT_STATES DP_STATES"
            "\n       engine --serve cpu|cuda|metal JOB   (rounds on stdin)"
            "\n       engine --self-test | --probe");
    const std::string backend = serve ? argv[2] : argv[2];
    require(backend == "cpu" || backend == "cuda" || backend == "metal",
            "unknown backend");
#ifndef __CUDACC__
    require(backend != "cuda",
            "CUDA backend unavailable in this build; compile engine.cu using nvcc");
#endif
#ifndef ECC_METAL
    require(backend != "metal",
            "Metal backend unavailable in this build; build engine_metal.mm on macOS");
#endif
    JobExt ext;
    Job job = load_job(argv[3], ext);
    if (!serve) {
        require(std::string(argv[5]) != std::string(argv[6]),
                "output state and DP paths must differ");
        std::cout << execute_round(backend, job, ext, argv[4], argv[5], argv[6]) << '\n';
        return 0;
    }
    // Serve mode keeps the validated job for the life of
    // the process: one tab-separated request per line, "round IN OUT DPS STEPS".
    // The round uses the job's lane count and the requested step count.
    std::string line;
    while (std::getline(std::cin, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line == "quit") return 0;
        const std::vector<std::string> p = split_tabs(line);
        require(p.size() == 5 && p[0] == "round", "serve: malformed request");
        require(!p[4].empty() && p[4].find_first_not_of("0123456789") == std::string::npos,
                "serve: steps must be decimal digits");
        const unsigned long steps = std::strtoul(p[4].c_str(), nullptr, 10);
        require(steps >= 1 && steps <= MAX_ROUND_STEPS, "serve: steps must be 1..1048576");
        job.steps_per_round = std::uint32_t(steps);
        std::cout << execute_round(backend, job, ext, p[1], p[2], p[3]) << std::endl;
    }
    return 0;
}
} // namespace ecc

int main(int argc, char** argv) {
    try { return ecc::run(argc, argv); }
    catch (const std::exception& error) {
        std::cerr << "engine: " << error.what() << '\n';
        return 1;
    }
}
