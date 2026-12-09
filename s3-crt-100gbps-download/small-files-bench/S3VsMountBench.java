import software.amazon.awssdk.core.ResponseInputStream;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.s3.S3Client;
import software.amazon.awssdk.services.s3.model.*;
import software.amazon.awssdk.http.apache.ApacheHttpClient;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicLong;

/**
 * S3 SDK (Java) vs Mountpoint — 小文件(4MB)多线程读取吞吐对比
 * 
 * 环境变量:
 *   S3_BUCKET  - 测试 bucket 名
 *   AWS_REGION - 默认 us-east-2
 * 
 * 用法: java -Xmx4g -jar s3bench-small.jar
 */
public class S3VsMountBench {
    static final String BUCKET = System.getenv().getOrDefault("S3_BUCKET", "YOUR_BUCKET");
    static final String PREFIX = "testdata";
    static final int NUM_FILES = 2000;
    static final String MOUNT_PATH = "/mnt/s3mp";
    static final int[] THREAD_COUNTS = {16, 32, 64, 128, 256};

    public static void main(String[] args) throws Exception {
        System.out.println("S3 SDK (Java) vs Mountpoint — Small Files Benchmark");
        System.out.printf("Bucket: %s | Files: %d x 4MB = %.1f GB%n", BUCKET, NUM_FILES, NUM_FILES * 4.0 / 1024);
        System.out.println("Thread counts: " + Arrays.toString(THREAD_COUNTS));
        System.out.println();

        List<String> summaryLines = new ArrayList<>();

        for (int threads : THREAD_COUNTS) {
            System.out.println("=".repeat(70));
            System.out.printf("Threads: %d%n", threads);
            System.out.println("=".repeat(70));

            // SDK best of 2
            double bestSdk = 0;
            for (int r = 1; r <= 2; r++) {
                double mbps = benchSdk(threads);
                System.out.printf("  SDK    run%d: %.1f MB/s (%.2f Gbps)%n", r, mbps, mbps * 8 / 1024);
                bestSdk = Math.max(bestSdk, mbps);
                Thread.sleep(1000);
            }

            // Mountpoint best of 2
            double bestMp = 0;
            for (int r = 1; r <= 2; r++) {
                dropCaches();
                double mbps = benchMountpoint(threads);
                System.out.printf("  Mount  run%d: %.1f MB/s (%.2f Gbps)%n", r, mbps, mbps * 8 / 1024);
                bestMp = Math.max(bestMp, mbps);
                Thread.sleep(1000);
            }

            summaryLines.add(String.format("%8d | %10.1f %8.2f | %10.1f %8.2f | %10.1fx",
                threads, bestSdk, bestSdk * 8 / 1024, bestMp, bestMp * 8 / 1024, bestSdk / bestMp));
        }

        System.out.println();
        System.out.println("=".repeat(70));
        System.out.println("SUMMARY (best of 2 runs per thread count)");
        System.out.println("=".repeat(70));
        System.out.printf("%8s | %10s %8s | %10s %8s | %11s%n",
            "Threads", "SDK MB/s", "Gbps", "Mount MB/s", "Gbps", "SDK/Mount");
        System.out.println("-".repeat(70));
        for (String line : summaryLines) System.out.println(line);
        System.out.println("\nDone.");
    }

    static double benchSdk(int threads) throws Exception {
        S3Client s3 = S3Client.builder()
            .region(Region.US_EAST_2)
            .httpClient(ApacheHttpClient.builder().maxConnections(threads + 16).build())
            .build();
        ExecutorService pool = Executors.newFixedThreadPool(threads);
        AtomicLong totalBytes = new AtomicLong(0);
        readOneS3(s3, 0); // warmup
        long t0 = System.nanoTime();
        List<Future<?>> futures = new ArrayList<>();
        for (int i = 0; i < NUM_FILES; i++) {
            final int idx = i;
            futures.add(pool.submit(() -> {
                try { totalBytes.addAndGet(readOneS3(s3, idx)); }
                catch (Exception e) { throw new RuntimeException(e); }
            }));
        }
        for (Future<?> f : futures) f.get();
        double elapsed = (System.nanoTime() - t0) / 1e9;
        pool.shutdown(); s3.close();
        return totalBytes.get() / (1024.0 * 1024) / elapsed;
    }

    static long readOneS3(S3Client s3, int idx) throws Exception {
        String key = String.format("%s/file_%04d.bin", PREFIX, idx);
        try (ResponseInputStream<GetObjectResponse> in = s3.getObject(
                GetObjectRequest.builder().bucket(BUCKET).key(key).build())) {
            byte[] buf = new byte[256 * 1024]; long total = 0; int n;
            while ((n = in.read(buf)) > 0) total += n;
            return total;
        }
    }

    static double benchMountpoint(int threads) throws Exception {
        Path base = Path.of(MOUNT_PATH, PREFIX);
        if (!Files.isDirectory(base)) { System.out.println("  Mount path not found"); return 0; }
        ExecutorService pool = Executors.newFixedThreadPool(threads);
        AtomicLong totalBytes = new AtomicLong(0);
        Files.readAllBytes(base.resolve("file_0000.bin")); // warmup
        long t0 = System.nanoTime();
        List<Future<?>> futures = new ArrayList<>();
        for (int i = 0; i < NUM_FILES; i++) {
            final int idx = i;
            futures.add(pool.submit(() -> {
                try {
                    byte[] data = Files.readAllBytes(base.resolve(String.format("file_%04d.bin", idx)));
                    totalBytes.addAndGet(data.length);
                } catch (Exception e) { throw new RuntimeException(e); }
            }));
        }
        for (Future<?> f : futures) f.get();
        double elapsed = (System.nanoTime() - t0) / 1e9;
        pool.shutdown();
        return totalBytes.get() / (1024.0 * 1024) / elapsed;
    }

    static void dropCaches() {
        try { new ProcessBuilder("bash","-c","sync && echo 3 > /proc/sys/vm/drop_caches").start().waitFor(); Thread.sleep(500); }
        catch (Exception ignored) {}
    }
}
