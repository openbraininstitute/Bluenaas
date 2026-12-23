```mermaid
graph
  api[API]
  subgraph redis[Redis]
    job_queues[Job queues]
    subgraph job_queues[Job queues]
      job_queue_interactive[Job queue: interactive-1cpu-2gb]
      job_queue_ondemand[Job queue: ondemand-4cpu-16gb]
    end
    job_results[Job results]
    job_streams[Job streams]
  end

  subgraph worker[Worker groups]
    subgraph worker_group_1[Interactive - always on, more by queue length]
      worker_1_1[Worker1]
      worker_1_2[Worker2]
      ...
      worker_1_N[WorkerN]
    end

    subgraph worker_group_2[On demand - started by queue length]
      worker_2_1[Worker1]
      worker_2_2[Worker2]
      ...
      worker_2_N[WorkerN]
    end
  end


  api -- put job --> job_queues
  api -- get result --> job_results
  api -- get streamed updates --> job_streams
  worker -- pull job --> job_queues
  worker -- send stream updates --> job_streams
```
